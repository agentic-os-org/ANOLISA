//! Fixed installed worker invocation, private file envelopes, and request-owned cancellation cleanup.

use std::fs::{File, OpenOptions};
use std::io::{Read, Seek, Write};
use std::os::unix::{fs::OpenOptionsExt as _, process::CommandExt as _};
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};
use std::sync::atomic::{AtomicBool, Ordering};
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

use asc_model_client::remote::RemoteModel;
use serde_json::{Value, json};
use sha2::{Digest as _, Sha256};

use crate::{
    Error, Result,
    bounded_json::{JsonBudget, JsonOutput},
    contracts::{array, text},
    source::{private_json, private_write, read_json},
};

const PROTOCOL: &str = "agent-sec-skill-score/worker-v1";

mod events;
mod lease;
#[cfg(test)]
mod report_tests;
use lease::Lease;

pub(crate) struct Runtime {
    lease: Lease,
    python: PathBuf,
    entry: PathBuf,
    image_ids: Value,
    inventory: Option<Value>,
    pub cleanup_status: String,
    pub resources: Vec<Value>,
}

impl Runtime {
    pub fn installed(prefix: &Path) -> Result<Self> {
        let root = if prefix == Path::new("/usr") {
            prefix.join("lib/agent-sec-core/skill-score")
        } else {
            prefix.join("lib/anolisa/sec-core-skill-score")
        };
        let manifest_path = root.join("runtime-manifest.json");
        let lock_path = root.join(".lifecycle.lock");
        let hint = "sec-core-skill-score is not prepared; run sudo agent-sec-cli skillsec score install-runtime";
        let manifest = manifest_path
            .metadata()
            .map_err(|e| Error::check("runtime.prepare", &manifest_path, hint, e))?;
        if !manifest.is_file() {
            return Err(Error::check(
                "runtime.prepare",
                &manifest_path,
                hint,
                Error::Runtime("manifest is not a regular file".into()),
            ));
        }
        lock_path
            .metadata()
            .map_err(|e| Error::check("runtime.prepare", &lock_path, hint, e))?;
        let lease = Lease::acquire(&root)?;
        let (recipe, manifest, digest) = installed_manifest(&root)?;
        let environment = root.join("environments").join(&digest);
        let ready_path = environment.join("ready.json");
        let ready = read_json(&ready_path, 1_048_576)
            .map_err(|error| Error::check("runtime.ready.read", &ready_path, hint, error))?;
        let base_version = base_version(prefix)?;
        if text(&recipe, "version") != base_version {
            return Err(Error::check(
                "runtime.manifest.verify",
                &manifest_path,
                "install matching ASC versions",
                Error::Runtime("base/optional scoring component mismatch".into()),
            ));
        }
        verify_ready(&manifest, &ready, &digest)
            .map_err(|e| Error::check("runtime.ready.verify", &ready_path, hint, e))?;
        let mut receipt_bytes = Vec::new();
        let receipt_path = environment.join("image-build.json");
        File::open(&receipt_path)
            .map_err(|e| Error::at_path("runtime.image-receipt.read", &receipt_path, e))?
            .take(1_048_577)
            .read_to_end(&mut receipt_bytes)
            .map_err(|e| Error::at_path("runtime.image-receipt.read", &receipt_path, e))?;
        let receipt = verify_image_build(&manifest, &ready, &digest, &receipt_bytes)
            .map_err(|e| Error::check("runtime.image-receipt.verify", &receipt_path, hint, e))?;
        let python = environment.join("python/bin/python3.12");
        let entry = environment.join("worker-entry.py");
        for path in [&python, &entry] {
            let hint = "installed scoring worker is missing; run sudo agent-sec-cli skillsec score install-runtime";
            let meta = path
                .metadata()
                .map_err(|e| Error::check("runtime.worker.inspect", path, hint, e))?;
            if !meta.is_file() {
                return Err(Error::check(
                    "runtime.worker.inspect",
                    path,
                    hint,
                    Error::Runtime("not a regular file".into()),
                ));
            }
        }
        require_system_docker()?;
        let deadline = Instant::now() + Duration::from_secs(45);
        let image_ids = resolve_image_ids(&receipt, |id| {
            docker_until(&["image".into(), "inspect".into(), id.into()], deadline)
        })
        .map_err(|e| Error::check("runtime.image.inspect", &receipt_path, hint, e))?;
        Ok(Self {
            lease,
            python,
            entry,
            inventory: ready.get("environment").cloned(),
            image_ids,
            cleanup_status: "complete".into(),
            resources: Vec::new(),
        })
    }

    pub fn invoke(&mut self, call: Invocation<'_>) -> Result<Value> {
        // Activation measured the immutable work image locally, including for preloaded archives.
        if call.operation == "environment"
            && let Some(inventory) = &self.inventory
            && inventory["docker_image"]
                .as_str()
                .is_some_and(|id| self.image_ids["work"] == id)
        {
            if call.cancelled.load(Ordering::Relaxed) {
                return Err(Error::Cancelled);
            }
            if Instant::now() >= call.deadline {
                return Err(Error::Deadline);
            }
            let mut result = inventory.clone();
            crate::redaction::redact_value(&mut result, call.model)?;
            EvidenceBudget::default().account_output(&serde_json::to_vec(&result)?, call.model)?;
            return Ok(result);
        }
        let request = self.prepare_request(&call)?;
        let mut command = self.command(call.model)?;
        command.arg(&request.input).arg(&request.output);
        self.lease.begin(&request.id, &request.project)?;
        let mut process = match command.spawn() {
            Ok(process) => process,
            Err(error) => {
                self.lease.complete(&request.id)?;
                return Err(Error::at_path("worker.spawn", &self.python, error));
            }
        };
        let readers = [
            process.stdout.take().map(log_reader),
            process.stderr.take().map(log_reader),
        ];
        let (execution, interrupted) = await_worker(&mut process, call.deadline, call.cancelled);
        let cleanup = cleanup_owned(&request.project, &request.id);
        let journal = if cleanup {
            self.lease.complete(&request.id)
        } else {
            Ok(())
        };
        self.record_cleanup(&request.id, cleanup && journal.is_ok());
        if !cleanup {
            return reject_unreclaimed(call.root, &request);
        }
        // Collection runs even if logs or the worker failed; raw evidence must never survive rejection.
        let logs = collect_logs(call.root, call.model, readers);
        let identify = |error| match error {
            Error::UnsafeEvidence { .. } => Error::UnsafeEvidence {
                request_id: request.id.clone(),
                compose_project: request.project.clone(),
            },
            other => other,
        };
        let events = sanitize_or_discard(call.root, call.model).map_err(identify)?;
        logs?;
        journal?;
        let status = execution?;
        if interrupted {
            return Err(if call.cancelled.load(Ordering::Relaxed) {
                Error::Cancelled
            } else {
                Error::Deadline
            });
        }
        read_response(
            &request,
            status,
            call.model,
            call.probe.map(|p| text(p, "id")),
            events,
        )
        .map_err(|error| match error {
            Error::Evidence { .. } => identify(discard(call.root, &error, "worker_events", None)),
            other => other,
        })
    }

    fn record_cleanup(&mut self, id: &str, complete: bool) {
        if !complete {
            self.cleanup_status = "pending".into();
        }
        if let Some(resource) = self
            .resources
            .iter_mut()
            .find(|r| text(r, "request_id") == id)
        {
            resource["cleanup_status"] = if complete { "complete" } else { "pending" }.into();
        }
    }

    fn prepare_request(&mut self, call: &Invocation<'_>) -> Result<Request> {
        std::fs::create_dir_all(call.root)
            .map_err(|e| Error::at_path("worker.request.directory", call.root, e))?;
        let id = uuid::Uuid::new_v4().simple().to_string();
        let project = format!("asc-score-{id}__env");
        let remaining = call
            .deadline
            .checked_duration_since(Instant::now())
            .ok_or(Error::Deadline)?;
        let deadline_ms = SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .map_err(|_| Error::Runtime("system clock precedes Unix epoch".into()))?
            .as_millis()
            + remaining.as_millis();
        let image_ids = &self.image_ids;
        let ownership = json!({"request_id":id,"compose_project":project,"created":false,"cleanup_status":"pending"});
        private_json(&call.root.join("ownership.json"), &ownership)?;
        self.resources.push(ownership);
        let mut request = json!({"schema_version":PROTOCOL,"request_id":id,"operation":call.operation,"skill_path":call.snapshot,"root":call.root,
            "timeout":remaining.as_secs_f64(),"deadline_unix_ms":deadline_ms,"compose_project":project,"probe":call.probe,"image_ids":image_ids,
            "config":{"model":call.model.model(),"docker_image":image_ids["work"],"claude_version":"2.1.143","timeout_seconds":600,"agentsight_traces":{}}});
        if call.operation == "run" {
            request["event_format"] = events::FORMAT.into();
        }
        let input = call.root.join("worker-input.json");
        let output = call.root.join("worker-output.json");
        private_json(&input, &request)?;
        Ok(Request {
            id,
            project,
            input,
            output,
        })
    }

    fn command(&self, model: &RemoteModel) -> Result<Command> {
        require_system_docker()?;
        let mut command = Command::new(&self.python);
        command
            .arg("-I")
            .arg(&self.entry)
            .env_clear()
            .envs(model.worker_environment())
            .process_group(0)
            .stdout(Stdio::piped())
            .stderr(Stdio::piped());
        for key in [
            "PATH",
            "HOME",
            "LANG",
            "LC_ALL",
            "SSL_CERT_FILE",
            "SSL_CERT_DIR",
        ] {
            if let Some(value) = std::env::var_os(key) {
                command.env(key, value);
            }
        }
        Ok(command)
    }
}

// A new recipe may be present while its environment is still being prepared.
// Only the marker published by the successful preparation selects a previous release.
fn installed_manifest(root: &Path) -> Result<(Value, Value, String)> {
    let hint = "run sudo agent-sec-cli skillsec score install-runtime";
    let recipe_path = root.join("runtime-manifest.json");
    let recipe_bytes = manifest_bytes(&recipe_path)
        .map_err(|e| Error::at_path("runtime.manifest.read", &recipe_path, e))?;
    let recipe: Value = serde_json::from_slice(&recipe_bytes)
        .map_err(|e| Error::check("runtime.manifest.parse", &recipe_path, hint, e))?;
    if text(&recipe, "schema") != "agent-sec-skill-score/runtime-v2"
        || text(&recipe, "component") != "sec-core-skill-score"
        || text(&recipe, "protocol_version") != PROTOCOL
    {
        return Err(Error::check(
            "runtime.manifest.verify",
            &recipe_path,
            "install matching ASC versions",
            Error::Runtime("installed recipe is incompatible with this scoring CLI".into()),
        ));
    }
    let active_path = root.join("active-manifest.json");
    let bytes = manifest_bytes(&active_path)
        .map_err(|e| Error::check("runtime.active-manifest.read", &active_path, hint, e))?;
    let digest = format!("{:x}", Sha256::digest(&bytes));
    let active: Value = serde_json::from_slice(&bytes)
        .map_err(|e| Error::check("runtime.active-manifest.parse", &active_path, hint, e))?;
    if ["schema", "component", "protocol_version", "worker_version"]
        .iter()
        .any(|key| active[*key] != recipe[*key])
    {
        return Err(Error::check(
            "runtime.active-manifest.verify",
            &active_path,
            hint,
            Error::Runtime("activated worker is incompatible with the installed recipe".into()),
        ));
    }
    Ok((recipe, active, digest))
}

fn manifest_bytes(path: &Path) -> std::io::Result<Vec<u8>> {
    use std::io::{Error, ErrorKind};
    let reader = OpenOptions::new()
        .read(true)
        .custom_flags(
            (rustix::fs::OFlags::NOFOLLOW | rustix::fs::OFlags::NONBLOCK)
                .bits()
                .cast_signed(),
        )
        .open(path)?;
    let metadata = reader.metadata()?;
    if !metadata.is_file() || metadata.len() > 1_048_576 {
        return Err(Error::new(
            ErrorKind::InvalidData,
            "expected a bounded regular runtime manifest",
        ));
    }
    let mut bytes = Vec::new();
    reader.take(1_048_577).read_to_end(&mut bytes)?;
    if bytes.len() > 1_048_576 {
        return Err(Error::new(
            ErrorKind::InvalidData,
            "runtime manifest exceeds limit",
        ));
    }
    Ok(bytes)
}

fn verify_ready(manifest: &Value, ready: &Value, digest: &str) -> Result<()> {
    if text(ready, "schema") != "agent-sec-skill-score/ready-v1"
        || text(ready, "manifest_sha256") != digest
    {
        return Err(Error::Runtime(
            "scoring ready state is incompatible with the installed manifest".into(),
        ));
    }
    for field in [
        "version",
        "source_commit",
        "protocol_version",
        "worker_version",
        "harbor_version",
    ] {
        if ready[field] != manifest[field] {
            return Err(Error::Runtime(format!(
                "scoring ready state mismatch: {field}"
            )));
        }
    }
    if ready["python_version"] != manifest["python"]["version"] {
        return Err(Error::Runtime(
            "scoring interpreter version mismatch".into(),
        ));
    }
    Ok(())
}

fn base_version(prefix: &Path) -> Result<String> {
    if prefix == Path::new("/usr") {
        return Ok(env!("CARGO_PKG_VERSION").to_owned());
    }
    let path = prefix.join("../../var/lib/anolisa/component-manifests/sec-core/component.toml");
    let base = std::fs::read_to_string(&path)
        .map_err(|e| Error::at_path("runtime.base-manifest.read", &path, e))?;
    base.lines()
        .find_map(|line| {
            line.trim()
                .strip_prefix("version")
                .and_then(|s| s.trim_start().strip_prefix('='))
                .map(|s| s.trim().trim_matches('"').to_owned())
        })
        .ok_or_else(|| {
            Error::check(
                "runtime.base-manifest.verify",
                &path,
                "repair the installed base component",
                Error::Runtime("installed base component version is missing".into()),
            )
        })
}

fn require_system_docker() -> Result<()> {
    if std::env::var_os("DOCKER_HOST").is_some() || std::env::var_os("DOCKER_CONTEXT").is_some() {
        return Err(Error::Runtime(
            "remote/custom Docker contexts are unsupported; use the validated local system daemon"
                .into(),
        ));
    }
    Ok(())
}

fn immutable_image_id(value: &str) -> bool {
    value.strip_prefix("sha256:").is_some_and(|digest| {
        digest.len() == 64
            && digest
                .bytes()
                .all(|byte| byte.is_ascii_digit() || (b'a'..=b'f').contains(&byte))
    })
}

fn verify_image_build(
    manifest: &Value,
    ready: &Value,
    digest: &str,
    bytes: &[u8],
) -> Result<Value> {
    if bytes.len() > 1_048_576
        || text(ready, "image_build_sha256") != format!("{:x}", Sha256::digest(bytes))
    {
        return Err(Error::Runtime(
            "image build receipt checksum mismatch; run sudo agent-sec-cli skillsec score install-runtime".into(),
        ));
    }
    let receipt: Value = serde_json::from_slice(bytes)?;
    if text(&receipt, "schema") != "agent-sec-skill-score/image-build-v1"
        || text(&receipt, "manifest_sha256") != digest
        || receipt["source_commit"] != manifest["source_commit"]
        || receipt["version"] != manifest["version"]
        || receipt["images"] != ready["images"]
    {
        return Err(Error::Runtime(
            "image build receipt differs from installed source release".into(),
        ));
    }
    Ok(receipt)
}

fn resolve_image_ids(
    manifest: &Value,
    mut inspect: impl FnMut(&str) -> Option<String>,
) -> Result<Value> {
    let images = array(manifest, "images");
    if images.len() != 2
        || ["work", "egress"].iter().any(|role| {
            images
                .iter()
                .filter(|image| {
                    text(image, "role") == *role
                        && immutable_image_id(text(image, "id"))
                        && image.get("manifest_id").is_none_or(|identity| {
                            identity.as_str().is_some_and(immutable_image_id)
                        })
                        && text(image, "platform") == "linux/amd64"
                })
                .count()
                != 1
        })
    {
        return Err(Error::Runtime("manifest needs exactly two Linux amd64 images with fixed config and optional manifest identities".into()));
    }
    let mut actual = json!({});
    for image in images {
        let role = text(image, "role");
        let allowed: Vec<&str> = ["id", "manifest_id"]
            .iter()
            .filter_map(|key| image.get(key).and_then(Value::as_str))
            .collect();
        for candidate in &allowed {
            let Some(output) = inspect(candidate) else {
                continue;
            };
            let values: Value = serde_json::from_str(&output)
                .map_err(|_| Error::Runtime(format!("local {role} image inspection is invalid")))?;
            let values = values
                .as_array()
                .filter(|values| values.len() == 1)
                .ok_or_else(|| {
                    Error::Runtime(format!("local {role} image inspection is invalid"))
                })?;
            let inspected = &values[0];
            if !allowed.contains(&text(inspected, "Id"))
                || text(inspected, "Os") != "linux"
                || text(inspected, "Architecture") != "amd64"
            {
                return Err(Error::Runtime(format!(
                    "local {role} image identity or platform differs from its verified build receipt"
                )));
            }
            actual[role] = inspected["Id"].clone();
            break;
        }
        if actual.get(role).is_none() {
            return Err(Error::Runtime(format!(
                "required local {role} image is unavailable; run sudo agent-sec-cli skillsec score install-runtime from its verified build sources"
            )));
        }
    }
    Ok(actual)
}

#[derive(Clone, Copy)]
pub(crate) struct Invocation<'a> {
    pub operation: &'a str,
    pub snapshot: &'a Path,
    pub probe: Option<&'a Value>,
    pub root: &'a Path,
    pub model: &'a RemoteModel,
    pub deadline: Instant,
    pub cancelled: &'a AtomicBool,
}

struct Request {
    id: String,
    project: String,
    input: PathBuf,
    output: PathBuf,
}

type LogReceiver = std::sync::mpsc::Receiver<std::io::Result<Vec<u8>>>;

fn await_worker(
    process: &mut std::process::Child,
    deadline: Instant,
    cancelled: &AtomicBool,
) -> (Result<std::process::ExitStatus>, bool) {
    let pid = i32::try_from(process.id())
        .ok()
        .and_then(rustix::process::Pid::from_raw);
    let mut interrupted = false;
    let execution = (|| {
        loop {
            if let Some(status) = process.try_wait()? {
                return Ok(status);
            }
            if cancelled.load(Ordering::Relaxed) || Instant::now() >= deadline {
                interrupted = true;
                if let Some(pid) = pid {
                    let _ = rustix::process::kill_process_group(pid, rustix::process::Signal::TERM);
                }
                let grace = Instant::now() + Duration::from_secs(45);
                while Instant::now() < grace && process.try_wait()?.is_none() {
                    std::thread::sleep(Duration::from_millis(100));
                }
                if let Some(pid) = pid {
                    let _ = rustix::process::kill_process_group(pid, rustix::process::Signal::KILL);
                }
                return Ok(process.wait()?);
            }
            std::thread::sleep(Duration::from_millis(100));
        }
    })();
    // Descendants must not keep pipes or mutate evidence after the worker exits.
    if let Some(pid) = pid {
        let _ = rustix::process::kill_process_group(pid, rustix::process::Signal::KILL);
    }
    if execution.is_err() {
        let _ = process.kill();
        let _ = process.wait();
    }
    (execution, interrupted)
}

fn collect_logs(root: &Path, model: &RemoteModel, readers: [Option<LogReceiver>; 2]) -> Result<()> {
    let path = root.join("worker.log");
    let mut log = OpenOptions::new()
        .write(true)
        .create_new(true)
        .mode(0o600)
        .open(&path)
        .map_err(|e| Error::at_path("worker.log.write", &path, e))?;
    for reader in readers {
        let bytes = reader
            .ok_or_else(|| Error::Runtime("worker log pipe unavailable".into()))?
            .recv_timeout(Duration::from_secs(2))
            .map_err(|_| {
                Error::Runtime("worker log pipe did not close after process cleanup".into())
            })??;
        log.write_all(
            crate::redaction::text(&model.redact(&String::from_utf8_lossy(&bytes))).as_bytes(),
        )
        .map_err(|e| Error::at_path("worker.log.write", &path, e))?;
    }
    Ok(())
}

// Debug formatting keeps diagnostic paths quoted and escapes control characters.
#[allow(clippy::unnecessary_debug_formatting)]
fn read_response(
    request: &Request,
    status: std::process::ExitStatus,
    model: &RemoteModel,
    probe_id: Option<&str>,
    records: Option<Vec<Value>>,
) -> Result<Value> {
    let mut response = read_json(&request.output, 32 * 1024 * 1024).map_err(|error| {
        // Do not echo rejected JSON or change an invalid worker response into an input error.
        let cause = match error {
            Error::File { source, .. } | Error::Io(source) => source.to_string(),
            _ => "worker returned no valid bounded response".into(),
        };
        Error::Runtime(model.redact_diagnostic(&format!(
            "stage=worker.response.read path={:?}: {cause}",
            request.output
        )))
    })?;
    if text(&response, "schema_version") != PROTOCOL || text(&response, "request_id") != request.id
    {
        return Err(Error::Runtime(
            "worker protocol/version/request identity mismatch".into(),
        ));
    }
    if text(&response["resources"], "compose_project") != request.project {
        return Err(Error::Runtime(
            "worker resource ownership response mismatch".into(),
        ));
    }
    if !status.success() || response.get("error").is_some_and(|e| !e.is_null()) {
        if response["error"]["code"] == "event_export_failed" {
            return Err(Error::evidence("invalid_transport"));
        }
        return Err(Error::Runtime(format!(
            "worker {}: {}",
            text(&response["error"], "stage"),
            model.redact(text(&response["error"], "message"))
        )));
    }
    let result = response
        .get_mut("result")
        .filter(|r| r.is_object())
        .map(Value::take)
        .ok_or_else(|| Error::Runtime("worker result is not an object".into()))?;
    if probe_id.is_some() && result["probe_id"].as_str() != probe_id {
        return Err(Error::Runtime(
            "worker result probe identity mismatch".into(),
        ));
    }
    if let Some(probe) = probe_id {
        let root = request
            .output
            .parent()
            .ok_or_else(|| Error::evidence("invalid_transport"))?;
        events::restore(root, probe, result, records)
    } else {
        Ok(result)
    }
}

fn log_reader(mut input: impl Read + Send + 'static) -> LogReceiver {
    let (sender, receiver) = std::sync::mpsc::channel();
    std::thread::spawn(move || {
        let result = (|| {
            let mut bytes = Vec::new();
            let mut buffer = [0; 8192];
            let mut exceeded = false;
            loop {
                let length = input.read(&mut buffer)?;
                if length == 0 {
                    break;
                }
                if bytes.len() + length <= 8 * 1024 * 1024 {
                    bytes.extend_from_slice(&buffer[..length]);
                } else {
                    exceeded = true;
                }
            }
            if exceeded {
                Err(std::io::Error::other("worker log exceeds 8 MiB"))
            } else {
                Ok(bytes)
            }
        })();
        let _ = sender.send(result);
    });
    receiver
}

fn docker_until(arguments: &[String], deadline: Instant) -> Option<String> {
    let budget = deadline
        .checked_duration_since(Instant::now())?
        .min(Duration::from_secs(20));
    let mut process = Command::new("docker")
        .args(["--host", "unix:///var/run/docker.sock"])
        .args(arguments)
        .stdout(Stdio::piped())
        .stderr(Stdio::null())
        .spawn()
        .ok()?;
    let output = log_reader(process.stdout.take()?);
    let started = Instant::now();
    loop {
        match process.try_wait() {
            Ok(Some(status)) => {
                if !status.success() {
                    return None;
                }
                return String::from_utf8(output.recv_timeout(Duration::from_secs(1)).ok()?.ok()?)
                    .ok();
            }
            Err(_) => {
                let _ = process.kill();
                let _ = process.wait();
                return None;
            }
            Ok(None) => {}
        }
        if started.elapsed() > budget {
            let _ = process.kill();
            let _ = process.wait();
            return None;
        }
        std::thread::sleep(Duration::from_millis(100));
    }
}

fn cleanup_owned(project: &str, request: &str) -> bool {
    let deadline = Instant::now() + Duration::from_secs(45);
    let docker = |arguments: &[String]| docker_until(arguments, deadline);
    let mut complete = true;
    for resource in ["container", "network", "volume"] {
        let args = vec![
            resource.into(),
            "ls".into(),
            if resource == "container" {
                "-aq".into()
            } else {
                "-q".into()
            },
            "--filter".into(),
            format!("label=com.docker.compose.project={project}"),
        ];
        let Some(output) = docker(&args) else {
            complete = false;
            continue;
        };
        for id in output.split_whitespace() {
            if id.len() > 255
                || !id
                    .bytes()
                    .all(|b| b.is_ascii_alphanumeric() || b"_.-".contains(&b))
                || !id.starts_with(|c: char| c.is_ascii_alphanumeric())
            {
                complete = false;
                continue;
            }
            let labels = if resource == "container" {
                "{{json .Config.Labels}}"
            } else {
                "{{json .Labels}}"
            };
            let inspected = docker(&[
                resource.into(),
                "inspect".into(),
                "--format".into(),
                labels.into(),
                id.into(),
            ])
            .and_then(|s| serde_json::from_str::<Value>(&s).ok());
            if inspected.as_ref().is_none_or(|v| {
                text(v, "com.docker.compose.project") != project
                    || text(v, "io.anolisa.skill-score.request") != request
            }) {
                complete = false;
                continue;
            }
            let mut remove = vec![resource.into(), "rm".into()];
            if resource == "container" {
                remove.push("-f".into());
            }
            remove.push(id.into());
            if docker(&remove).is_none() {
                complete = false;
            }
        }
        if docker(&args).is_none_or(|s| !s.trim().is_empty()) {
            complete = false;
        }
    }
    complete
}

fn reject_unreclaimed(root: &Path, request: &Request) -> Result<Value> {
    // Keep recovery coordinates outside the exportable evidence tree, even when disposal fails.
    let recovery = tempfile::Builder::new()
        .prefix("asc-score-recovery-")
        .tempdir_in("/tmp")
        .map(tempfile::TempDir::keep);
    let recorded = recovery.and_then(|directory| {
        let path = directory.join("resources.json");
        private_json(
            &path,
            &json!({"request_id":request.id,"compose_project":request.project,
            "cleanup_status":"pending","evidence_available":false}),
        )
        .map_err(|_| std::io::Error::other("cannot write recovery coordinates"))?;
        Ok(path)
    });
    remove_request_tree(root).map_err(|_| Error::UnsafeEvidence {
        request_id: request.id.clone(),
        compose_project: request.project.clone(),
    })?;
    let record = recorded.map_or_else(
        |_| "record unavailable".to_owned(),
        |path| path.display().to_string(),
    );
    Err(Error::Runtime(format!(
        "cleanup unconfirmed; raw evidence discarded; request={}, compose_project={}, private recovery={record}",
        request.id, request.project
    )))
}

fn sanitize_or_discard(root: &Path, model: &RemoteModel) -> Result<Option<Vec<Value>>> {
    sanitize_with_budget(root, model, EvidenceBudget::default())
}

fn sanitize_with_budget(
    root: &Path,
    model: &RemoteModel,
    mut budget: EvidenceBudget,
) -> Result<Option<Vec<Value>>> {
    if let Err(error) = validate_evidence_tree(root, model, &mut budget) {
        return Err(discard(root, &error, budget.file, budget.line));
    }
    Ok(budget.events)
}

fn discard(root: &Path, error: &Error, file: &'static str, line: Option<usize>) -> Error {
    discard_with_log(root, error, file, line, std::io::stderr())
}

fn discard_with_log(
    root: &Path,
    error: &Error,
    file: &'static str,
    line: Option<usize>,
    mut log: impl Write,
) -> Error {
    // A full log volume must not prevent cleanup or mask a failed removal.
    let cleanup = remove_request_tree(root);
    let event = events::diagnostic(root, error, file, line);
    let _ = writeln!(log, "[skill-score] Evidence rejected: diagnostic={event}");
    if cleanup.is_err() {
        return Error::UnsafeEvidence {
            request_id: String::new(),
            compose_project: String::new(),
        };
    }
    Error::Runtime("unsafe or oversized evidence rejected; raw request directory removed".into())
}

fn remove_request_tree(root: &Path) -> Result<()> {
    use rustix::fs::{Mode, OFlags, openat};
    let parent = root
        .parent()
        .ok_or_else(|| Error::Runtime("request directory lacks parent".into()))?;
    let name = root
        .file_name()
        .ok_or_else(|| Error::Runtime("request directory lacks name".into()))?;
    let parent = File::from(openat(
        rustix::fs::CWD,
        parent,
        OFlags::RDONLY | OFlags::DIRECTORY | OFlags::NOFOLLOW | OFlags::CLOEXEC,
        Mode::empty(),
    )?);
    remove_owned_entry(&parent, name, 0)
}

fn remove_owned_entry(parent: &File, name: &std::ffi::OsStr, depth: usize) -> Result<()> {
    use rustix::fs::{AtFlags, Mode, OFlags, fchmod, openat, unlinkat};
    if depth > 128 {
        return Err(Error::Runtime(
            "rejected evidence exceeds safe removal depth".into(),
        ));
    }
    // Delete non-directories first: this unlinks symlinks and hard links without touching their targets.
    match unlinkat(parent, name, AtFlags::empty()) {
        Ok(()) | Err(rustix::io::Errno::NOENT) => return Ok(()),
        Err(rustix::io::Errno::ISDIR | rustix::io::Errno::PERM) => {}
        Err(error) => return Err(error.into()),
    }
    let directory = File::from(openat(
        parent,
        name,
        OFlags::RDONLY | OFlags::DIRECTORY | OFlags::NOFOLLOW | OFlags::CLOEXEC,
        Mode::empty(),
    )?);
    fchmod(&directory, Mode::from_raw_mode(0o700))?;
    let descriptor = std::os::fd::AsRawFd::as_raw_fd(&directory);
    for entry in std::fs::read_dir(format!("/proc/self/fd/{descriptor}"))? {
        remove_owned_entry(&directory, &entry?.file_name(), depth + 1)?;
    }
    unlinkat(parent, name, AtFlags::REMOVEDIR)?;
    Ok(())
}

fn validate_evidence_tree(
    root: &Path,
    model: &RemoteModel,
    budget: &mut EvidenceBudget,
) -> Result<()> {
    use rustix::fs::{Mode, OFlags, openat};
    let directory = File::from(openat(
        rustix::fs::CWD,
        root,
        OFlags::RDONLY | OFlags::DIRECTORY | OFlags::NOFOLLOW | OFlags::CLOEXEC,
        Mode::empty(),
    )?);
    let mut manifest = JsonOutput::new(budget.output_limit());
    manifest.write_all(MANIFEST_PREFIX)?;
    collect_evidence(&directory, Path::new(""), model, budget, &mut manifest)?;
    budget.file = "directory";
    manifest.write_all(b"]}")?;
    budget.account_output(&manifest.bytes, model)?;
    let descriptor = std::os::fd::AsRawFd::as_raw_fd(&directory);
    private_write(
        &PathBuf::from(format!("/proc/self/fd/{descriptor}")).join("collection-manifest.json"),
        |file| Ok(file.write_all(&manifest.bytes)?),
    )
}

const MANIFEST_PREFIX: &[u8] = br#"{"files":["#;
const MAX_EVIDENCE_FILE: usize = 64 * 1024 * 1024;
const MAX_EVIDENCE_REQUEST: usize = 256 * 1024 * 1024;

struct EvidenceBudget {
    // Carry only records from the fixed, controller-owned file through validation.
    events: Option<Vec<Value>>,
    file: &'static str,
    line: Option<usize>,
    bytes: u64,
    entries: usize,
    json: JsonBudget,
    output_file: usize,
    output_remaining: usize,
}

impl Default for EvidenceBudget {
    fn default() -> Self {
        Self {
            events: None,
            file: "directory",
            line: None,
            bytes: 0,
            entries: 0,
            json: JsonBudget::default(),
            output_file: MAX_EVIDENCE_FILE,
            output_remaining: MAX_EVIDENCE_REQUEST,
        }
    }
}

impl EvidenceBudget {
    fn output_limit(&self) -> usize {
        self.output_file.min(self.output_remaining)
    }

    fn account_output(&mut self, bytes: &[u8], model: &RemoteModel) -> Result<()> {
        if bytes.len() > self.output_limit() {
            return Err(Error::limit(
                "byte_limit_exceeded",
                bytes.len() as u64,
                self.output_limit() as u64,
            ));
        }
        if model.contains_secret(bytes) {
            return Err(Error::evidence("credential"));
        }
        self.output_remaining -= bytes.len();
        Ok(())
    }
}

fn redact_evidence(
    path: &Path,
    mut bytes: Vec<u8>,
    model: &RemoteModel,
    budget: &mut EvidenceBudget,
) -> Result<Vec<u8>> {
    let lines = path
        .extension()
        .and_then(|ext| ext.to_str())
        .is_some_and(|ext| ext.eq_ignore_ascii_case("jsonl") || ext.eq_ignore_ascii_case("ndjson"));
    // Harbor invokes Claude with --output-format=stream-json and redirects stderr into this file.
    let claude_stream = path
        .file_name()
        .is_some_and(|name| name == "claude-code.txt");
    let Ok(content) = std::str::from_utf8(&bytes) else {
        if lines || claude_stream {
            return Err(Error::evidence("invalid_record"));
        }
        model.redact_bytes(&mut bytes);
        return Ok(bytes);
    };
    let mut output = JsonOutput::new(budget.output_limit());
    if !lines
        && !claude_stream
        && let Some(mut value) = budget.json.parse(content)?
    {
        crate::redaction::redact_with_budget(&mut value, model, &mut budget.json)?;
        output.append(&value)?;
    } else {
        let write_text = |out: &mut JsonOutput, text: &str| -> Result<()> {
            if !text.is_empty() {
                out.write_all(
                    crate::redaction::text(&model.redact_without_growth(text)).as_bytes(),
                )?;
            }
            Ok(())
        };
        let mut offset = 0;
        let mut text_start = 0;
        let capture = path == Path::new(events::FILE);
        if capture {
            budget.events = Some(Vec::new());
        }
        for (index, line) in content.split_inclusive('\n').enumerate() {
            budget.line = Some(index + 1);
            let start = offset;
            offset += line.len();
            let trimmed = line.trim();
            if capture && (trimmed.is_empty() || !line.ends_with('\n')) {
                return Err(Error::evidence("invalid_record"));
            }
            if trimmed.is_empty() || (!lines && !trimmed.starts_with(['{', '[', '"'])) {
                continue;
            }
            let Some(mut record) = budget.json.parse(trimmed)? else {
                if lines {
                    return Err(Error::evidence("invalid_record"));
                }
                continue;
            };
            // Keep contiguous diagnostics together so multiline private keys are masked as a unit.
            write_text(&mut output, &content[text_start..start])?;
            crate::redaction::redact_with_budget(&mut record, model, &mut budget.json)?;
            output.append(&record)?;
            if capture && let Some(events) = &mut budget.events {
                if !record.is_object() {
                    return Err(Error::evidence("invalid_record"));
                }
                events.push(record);
            }
            if line.ends_with('\n') {
                output.write_all(b"\n")?;
            }
            text_start = offset;
        }
        budget.line = None;
        write_text(&mut output, &content[text_start..])?;
    }
    Ok(output.bytes)
}

fn collect_evidence(
    directory: &File,
    relative: &Path,
    model: &RemoteModel,
    budget: &mut EvidenceBudget,
    manifest: &mut JsonOutput,
) -> Result<()> {
    use rustix::fs::{Mode, OFlags, openat};
    use std::os::unix::{ffi::OsStrExt as _, fs::MetadataExt as _};
    let descriptor = std::os::fd::AsRawFd::as_raw_fd(directory);
    let entries = std::fs::read_dir(format!("/proc/self/fd/{descriptor}"))?;
    for entry in entries {
        let name = entry?.file_name();
        let path = relative.join(&name);
        budget.file = match path.to_str() {
            Some(events::FILE) => "worker_events",
            Some("worker-output.json") => "worker_output",
            _ => "artifact",
        };
        if model.contains_secret(path.as_os_str().as_bytes()) {
            return Err(Error::evidence("credential"));
        }
        budget.entries += 1;
        if budget.entries > 20_000 {
            return Err(Error::limit(
                "entry_limit_exceeded",
                budget.entries as u64,
                20_000,
            ));
        }
        if path.components().count() > 64 {
            return Err(Error::limit(
                "entry_limit_exceeded",
                path.components().count() as u64,
                64,
            ));
        }
        let opened = openat(
            directory,
            &name,
            OFlags::RDWR | OFlags::NOFOLLOW | OFlags::NONBLOCK | OFlags::CLOEXEC,
            Mode::empty(),
        );
        let mut file = match opened {
            Ok(file) => File::from(file),
            Err(rustix::io::Errno::ISDIR) => {
                let child = File::from(openat(
                    directory,
                    &name,
                    OFlags::RDONLY | OFlags::DIRECTORY | OFlags::NOFOLLOW | OFlags::CLOEXEC,
                    Mode::empty(),
                )?);
                collect_evidence(&child, &path, model, budget, manifest)?;
                continue;
            }
            Err(error) => return Err(error.into()),
        };
        let bytes = read_evidence_file(&mut file, budget)?;
        let raw_digest = Sha256::digest(&bytes);
        let redacted = redact_evidence(&path, bytes, model, budget)?;
        budget.account_output(&redacted, model)?;
        if Sha256::digest(&redacted) != raw_digest {
            // Reuse the verified descriptor: parent swaps and links cannot redirect writes.
            file.rewind()?;
            file.write_all(&redacted)?;
            file.set_len(redacted.len() as u64)?;
            if file.metadata()?.nlink() != 1 {
                return Err(Error::evidence("unsafe_file"));
            }
        }
        if manifest.bytes.len() > MANIFEST_PREFIX.len() {
            manifest.write_all(b",")?;
        }
        manifest.append(&json!({"path":path,"collected_sha256":format!("{raw_digest:x}"),"producer":"worker/observed-container","modifiable_by":["evaluated-container-before-collection"],"authenticity":"untrusted observations require independent attribution"}))?;
    }
    Ok(())
}

fn read_evidence_file(file: &mut File, budget: &mut EvidenceBudget) -> Result<Vec<u8>> {
    use std::os::unix::fs::MetadataExt as _;
    let metadata = file.metadata()?;
    if !metadata.is_file() || metadata.nlink() != 1 {
        return Err(Error::evidence("unsafe_file"));
    }
    budget.bytes += metadata.len();
    if metadata.len() > MAX_EVIDENCE_FILE as u64 {
        return Err(Error::limit(
            "byte_limit_exceeded",
            metadata.len(),
            MAX_EVIDENCE_FILE as u64,
        ));
    }
    if budget.bytes > MAX_EVIDENCE_REQUEST as u64 {
        return Err(Error::limit(
            "byte_limit_exceeded",
            budget.bytes,
            MAX_EVIDENCE_REQUEST as u64,
        ));
    }
    let mut bytes = Vec::new();
    std::io::Read::by_ref(file)
        .take(MAX_EVIDENCE_FILE as u64 + 1)
        .read_to_end(&mut bytes)?;
    let after = file.metadata()?;
    if bytes.len() as u64 != metadata.len()
        || after.len() != metadata.len()
        || after.nlink() != 1
        || after.mtime() != metadata.mtime()
        || after.mtime_nsec() != metadata.mtime_nsec()
        || after.ctime() != metadata.ctime()
        || after.ctime_nsec() != metadata.ctime_nsec()
    {
        return Err(Error::evidence("unsafe_file"));
    }
    Ok(bytes)
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::collections::BTreeMap;

    fn model() -> Result<RemoteModel> {
        model_with_key("worker-test-key-value")
    }

    fn model_with_key(key: &str) -> Result<RemoteModel> {
        Ok(RemoteModel::resolve(
            Path::new("/nonexistent/score-worker-test"),
            &BTreeMap::from([
                ("ANTHROPIC_API_KEY".into(), key.into()),
                (
                    "ANTHROPIC_BASE_URL".into(),
                    "https://dashscope.aliyuncs.com/apps/anthropic".into(),
                ),
            ]),
        )?)
    }

    #[test]
    fn rpm_recipe_alone_reports_the_explicit_install_command() -> Result<()> {
        let prefix = tempfile::tempdir()?;
        let root = prefix.path().join("lib/anolisa/sec-core-skill-score");
        std::fs::create_dir_all(&root)?;
        std::fs::write(root.join("runtime-manifest.json"), b"{}")?;
        let Err(error) = Runtime::installed(prefix.path()) else {
            panic!("a base-only installation cannot execute a worker");
        };
        assert!(
            error
                .to_string()
                .contains("sudo agent-sec-cli skillsec score install-runtime")
        );
        Ok(())
    }

    #[test]
    fn activation_selects_only_the_prepared_compatible_release() -> Result<()> {
        let directory = tempfile::tempdir()?;
        let root = directory.path();
        let recipe_path = root.join("runtime-manifest.json");
        let active_path = root.join("active-manifest.json");
        let mut recipe = json!({"schema":"agent-sec-skill-score/runtime-v2", "component":"sec-core-skill-score",
            "protocol_version":PROTOCOL, "worker_version":"0.10.0", "version":"1.0"});
        let old = serde_json::to_vec(&recipe)?;
        let old_digest = format!("{:x}", Sha256::digest(&old));
        std::fs::write(&recipe_path, &old)?;
        let error = installed_manifest(root).unwrap_err().to_string();
        assert!(error.contains("stage=runtime.active-manifest.read"));
        assert!(error.contains("sudo agent-sec-cli skillsec score install-runtime"));
        std::fs::write(&active_path, &old)?;
        assert_eq!(installed_manifest(root)?.2, old_digest);
        recipe["version"] = json!("1.1");
        let new = serde_json::to_vec(&recipe)?;
        std::fs::write(&recipe_path, &new)?;
        let (candidate, active, digest) = installed_manifest(root)?;
        assert_eq!(candidate["version"], "1.1");
        assert_eq!(active["version"], "1.0");
        assert_eq!(digest, old_digest);
        recipe["worker_version"] = json!("0.11.0");
        std::fs::write(&recipe_path, serde_json::to_vec(&recipe)?)?;
        assert!(installed_manifest(root).is_err());
        std::fs::write(&recipe_path, &new)?;
        std::fs::write(&active_path, b"{}")?;
        assert!(installed_manifest(root).is_err());
        std::fs::write(&active_path, &new)?;
        assert_eq!(
            installed_manifest(root)?.2,
            format!("{:x}", Sha256::digest(new))
        );
        std::fs::remove_file(&active_path)?;
        std::os::unix::fs::symlink(&recipe_path, &active_path)?;
        assert!(installed_manifest(root).is_err());
        Ok(())
    }

    #[test]
    fn incomplete_installation_identifies_the_exact_missing_file() -> Result<()> {
        let directory = tempfile::tempdir()?;
        let prefix = directory.path().join("usr/local");
        let root = prefix.join("lib/anolisa/sec-core-skill-score");
        std::fs::create_dir_all(&root)?;
        let manifest = json!({"schema":"agent-sec-skill-score/runtime-v2",
            "component":"sec-core-skill-score","protocol_version":PROTOCOL,
            "version":"fixture-version"});
        let bytes = serde_json::to_vec(&manifest)?;
        std::fs::write(root.join("runtime-manifest.json"), &bytes)?;
        std::fs::write(root.join("active-manifest.json"), &bytes)?;
        drop(Lease::fixture(&root)?);
        std::fs::remove_dir(root.join("requests"))?;
        let assert_missing = |stage: &str, path: &Path| {
            let Err(error) = Runtime::installed(&prefix) else {
                panic!("incomplete runtime must fail before worker execution");
            };
            assert!(
                matches!(&error, Error::File { source, .. } if source.raw_os_error() == Some(2)),
                "{error}"
            );
            let text = error.to_string();
            assert!(text.contains(&format!("stage={stage}")), "{text}");
            assert!(text.contains(&format!("path={path:?}")), "{text}");
        };
        assert_missing("runtime.requests.open", &root.join("requests"));
        drop(Lease::fixture(&root)?);
        let digest = format!("{:x}", Sha256::digest(&bytes));
        let environment = root.join("environments").join(&digest);
        std::fs::create_dir_all(&environment)?;
        let mut ready = manifest.clone();
        ready["schema"] = json!("agent-sec-skill-score/ready-v1");
        ready["manifest_sha256"] = json!(digest);
        std::fs::write(environment.join("ready.json"), serde_json::to_vec(&ready)?)?;
        let base = prefix.join("../../var/lib/anolisa/component-manifests/sec-core/component.toml");
        assert_missing("runtime.base-manifest.read", &base);
        std::fs::create_dir_all(base.parent().unwrap())?;
        std::fs::write(&base, "[component]\nversion = \"fixture-version\"\n")?;
        assert_missing(
            "runtime.image-receipt.read",
            &environment.join("image-build.json"),
        );
        Ok(())
    }

    #[test]
    fn missing_worker_executable_reports_spawn_path_and_releases_request() -> Result<()> {
        if std::env::var_os("ASC_SCORE_WORKER_SPAWN_TEST_CHILD").is_none() {
            // Isolate runner Docker settings without mutating the parallel test process.
            let output = Command::new(std::env::current_exe()?)
                .args([
                    "--exact",
                    "worker::tests::missing_worker_executable_reports_spawn_path_and_releases_request",
                    "--nocapture",
                ])
                .env("ASC_SCORE_WORKER_SPAWN_TEST_CHILD", "1")
                .env_remove("DOCKER_HOST")
                .env_remove("DOCKER_CONTEXT")
                .output()?;
            let stdout = String::from_utf8_lossy(&output.stdout);
            assert!(
                output.status.success(),
                "{stdout} {}",
                String::from_utf8_lossy(&output.stderr)
            );
            assert!(stdout.contains("1 passed; 0 failed"), "{stdout}");
            return Ok(());
        }
        let directory = tempfile::tempdir()?;
        let python = directory.path().join("missing python");
        let mut runtime = Runtime {
            lease: Lease::fixture(directory.path())?,
            python: python.clone(),
            entry: directory.path().join("worker-entry.py"),
            image_ids: json!({"work":"unused", "egress":"unused"}),
            inventory: None,
            cleanup_status: "complete".into(),
            resources: Vec::new(),
        };
        let model = model()?;
        let root = directory.path().join("environment");
        let command = runtime.command(&model)?;
        assert!(
            command
                .get_args()
                .all(|arg| !model.contains_secret(arg.as_encoded_bytes()))
        );
        for key in ["ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN"] {
            assert!(command.get_envs().any(|(name, value)| name == key
                && value == Some(std::ffi::OsStr::new("worker-test-key-value"))));
        }
        let cancelled = AtomicBool::new(false);
        let invocation = || Invocation {
            operation: "environment",
            snapshot: directory.path(),
            probe: None,
            root: &root,
            model: &model,
            deadline: Instant::now() + Duration::from_secs(5),
            cancelled: &cancelled,
        };
        runtime.inventory = Some(
            json!({"docker_image":"unused","executables":{"python":"/bin/python"},
            "python_packages":{"test":"worker-test-key-value","token":"baked-credential"}}),
        );
        let cached = runtime.invoke(invocation())?;
        assert_eq!(cached["executables"]["python"], "/bin/python");
        assert!(!cached.to_string().contains("worker-test-key-value"));
        assert_eq!(cached["python_packages"]["token"], "[REDACTED]");
        assert!(runtime.resources.is_empty());
        assert!(!root.exists());
        for inventory in [None, Some(json!({"docker_image":"previous-image"}))] {
            runtime.inventory = inventory;
            let error = runtime.invoke(invocation()).unwrap_err();
            assert!(
                matches!(&error, Error::File { stage: "worker.spawn", source, .. }
                if source.raw_os_error() == Some(2)),
                "{error}"
            );
            assert!(error.to_string().contains(&format!("path={python:?}")));
            assert!(!error.to_string().contains("worker-test-key-value"));
        }
        assert_eq!(
            std::fs::read_dir(directory.path().join("requests"))?.count(),
            0
        );
        Ok(())
    }

    #[test]
    fn missing_worker_outputs_identify_paths_without_echoing_rejected_content() -> Result<()> {
        use std::os::unix::process::ExitStatusExt as _;

        let directory = tempfile::tempdir()?;
        let root = directory.path().join("missing environment");
        let model = model()?;
        let error = collect_logs(&root, &model, [None, None]).unwrap_err();
        assert!(
            matches!(&error, Error::File { stage: "worker.log.write", source, .. }
            if source.raw_os_error() == Some(2)),
            "{error}"
        );
        assert!(
            error
                .to_string()
                .contains(&format!("path={:?}", root.join("worker.log")))
        );

        let request = Request {
            id: "fixture-request".into(),
            project: "fixture-project".into(),
            input: directory.path().join("worker-input.json"),
            output: directory.path().join("worker-output.json"),
        };
        let error = read_response(
            &request,
            std::process::ExitStatus::from_raw(256),
            &model,
            None,
            None,
        )
        .unwrap_err();
        assert!(matches!(&error, Error::Runtime(_)), "{error}");
        let text = error.to_string();
        assert!(text.contains("stage=worker.response.read"), "{text}");
        assert!(
            text.contains(&format!("path={:?}", request.output)),
            "{text}"
        );
        assert!(text.contains("os error 2"), "{text}");

        std::fs::write(&request.output, "private rejected response")?;
        let error = read_response(
            &request,
            std::process::ExitStatus::from_raw(256),
            &model,
            None,
            None,
        )
        .unwrap_err();
        assert!(matches!(&error, Error::Runtime(_)), "{error}");
        let text = error.to_string();
        assert!(text.contains("stage=worker.response.read"), "{text}");
        assert!(!text.contains("private rejected response"), "{text}");
        assert!(text.contains("no valid bounded response"), "{text}");
        std::fs::remove_file(&request.output)?;
        let mut response = json!({"schema_version": PROTOCOL, "request_id": request.id,
            "resources": {"compose_project":request.project}, "result": {"events":[],"catalog":{}}});
        for actual in [None, Some("other"), Some("baseline")] {
            response["result"]["probe_id"] = json!(actual);
            private_json(&request.output, &response)?;
            let status = std::process::ExitStatus::from_raw(0);
            let result = read_response(&request, status, &model, Some("baseline"), None);
            if actual == Some("baseline") {
                assert_eq!(result?, response["result"]);
            } else {
                assert!(
                    result
                        .unwrap_err()
                        .to_string()
                        .contains("probe identity mismatch")
                );
            }
            std::fs::remove_file(&request.output)?;
        }
        Ok(())
    }

    #[test]
    fn image_build_receipt_binds_source_ready_and_exact_bytes() {
        let manifest = json!({"source_commit":"a".repeat(40),"version":"1.1.0"});
        let receipt = json!({"schema":"agent-sec-skill-score/image-build-v1",
            "manifest_sha256":"b".repeat(64),"source_commit":manifest["source_commit"],
            "version":"1.1.0","images":[{"role":"work"},{"role":"egress"}]});
        let bytes = serde_json::to_vec(&receipt).unwrap();
        let ready = json!({"images":receipt["images"],
            "image_build_sha256":format!("{:x}", Sha256::digest(&bytes))});
        assert!(verify_image_build(&manifest, &ready, &"b".repeat(64), &bytes).is_ok());
        for field in [
            "schema",
            "manifest_sha256",
            "source_commit",
            "version",
            "images",
        ] {
            let mut changed = receipt.clone();
            changed[field] = json!("changed");
            let bytes = serde_json::to_vec(&changed).unwrap();
            let mut matching_hash = ready.clone();
            matching_hash["image_build_sha256"] = json!(format!("{:x}", Sha256::digest(&bytes)));
            assert!(
                verify_image_build(&manifest, &matching_hash, &"b".repeat(64), &bytes).is_err()
            );
        }
        assert!(verify_image_build(&manifest, &ready, &"b".repeat(64), b"{}").is_err());
    }

    #[test]
    fn evidence_symlinks_and_hardlinks_never_redirect_redaction() -> Result<()> {
        let root = tempfile::tempdir()?;
        let external = tempfile::tempdir()?;
        let target = external.path().join("private");
        std::fs::write(&target, "worker-test-key-value")?;
        std::os::unix::fs::symlink(external.path(), root.path().join("subdir"))?;
        assert!(
            validate_evidence_tree(root.path(), &model()?, &mut EvidenceBudget::default()).is_err()
        );
        assert_eq!(std::fs::read_to_string(&target)?, "worker-test-key-value");
        std::fs::remove_file(root.path().join("subdir"))?;
        std::fs::hard_link(&target, root.path().join("linked"))?;
        assert!(
            validate_evidence_tree(root.path(), &model()?, &mut EvidenceBudget::default()).is_err()
        );
        assert_eq!(std::fs::read_to_string(&target)?, "worker-test-key-value");
        Ok(())
    }

    #[test]
    fn collection_preserves_raw_digest_and_redacts_structured_secrets() -> Result<()> {
        let root = tempfile::tempdir()?;
        std::fs::create_dir(root.path().join("nested"))?;
        let raw =
            br#"{"authorization":"Bearer arbitrary-secret","message":"worker-test-key-value"}"#;
        std::fs::write(root.path().join("nested/event.json"), raw)?;
        validate_evidence_tree(root.path(), &model()?, &mut EvidenceBudget::default())?;
        let stored = std::fs::read_to_string(root.path().join("nested/event.json"))?;
        assert!(!stored.contains("arbitrary-secret"));
        assert!(!stored.contains("worker-test-key-value"));
        let manifest = read_json(&root.path().join("collection-manifest.json"), 65_536)?;
        assert_eq!(
            manifest["files"][0]["collected_sha256"],
            format!("{:x}", Sha256::digest(raw))
        );
        assert!(text(&manifest["files"][0], "authenticity").contains("untrusted"));
        Ok(())
    }
    #[test]
    fn exported_json_cannot_reconstitute_credentials_from_escaped_keys_or_values() -> Result<()> {
        let root = tempfile::tempdir()?;
        let path = root.path().join("escaped.json");
        let inner = r#"{"worker-test-\u006bey-value":"drop","message":"worker-test-\u006bey-value","safe":1}"#;
        let raw = format!(
            r#"{{"direct":{inner},"encoded":{}}}"#,
            serde_json::to_string(inner)?
        );
        let model = model()?;
        assert!(!model.contains_secret(raw.as_bytes()));
        std::fs::write(&path, raw)?;
        sanitize_or_discard(root.path(), &model)?;
        let exported = std::fs::read(&path)?;
        assert!(!model.contains_secret(&exported));
        let value: Value = serde_json::from_slice(&exported)?;
        let nested: Value = serde_json::from_str(value["encoded"].as_str().expect("nested JSON"))?;
        assert_eq!(value["direct"], json!({"message":"[REDACTED]","safe":1}));
        assert_eq!(nested, value["direct"]);
        Ok(())
    }

    #[test]
    fn json_lines_exports_preserve_records_and_redact_each_decoded_value() -> Result<()> {
        let root = tempfile::tempdir()?;
        let raw = r#"{"worker-test-\u006bey-value":"drop","keep":1}

{"nested":"{\"message\":\"worker-test-\\u006bey-value\"}"}"#;
        let model = model()?;
        for extension in ["jsonl", "ndjson"] {
            std::fs::write(root.path().join(format!("events.{extension}")), raw)?;
        }
        sanitize_or_discard(root.path(), &model)?;
        for extension in ["jsonl", "ndjson"] {
            let exported =
                std::fs::read_to_string(root.path().join(format!("events.{extension}")))?;
            let lines = exported.split('\n').collect::<Vec<_>>();
            assert_eq!(lines.len(), 3);
            assert_eq!(serde_json::from_str::<Value>(lines[0])?, json!({"keep":1}));
            assert_eq!(lines[1], "");
            let last: Value = serde_json::from_str(lines[2])?;
            let nested: Value = serde_json::from_str(last["nested"].as_str().expect("JSON text"))?;
            assert_eq!(nested, json!({"message":"[REDACTED]"}));
            assert!(!model.contains_secret(exported.as_bytes()));
        }
        Ok(())
    }

    #[test]
    fn json_lines_validate_original_syntax_before_masking_short_keys() -> Result<()> {
        let model = model_with_key("x\"y")?;
        let mut budget = EvidenceBudget::default();
        let path = Path::new("trace.jsonl");
        let good = br#"{"detail":"x\"yx\"y"}"#;
        let safe = redact_evidence(path, good.to_vec(), &model, &mut budget)?;
        assert_eq!(
            serde_json::from_slice::<Value>(&safe)?,
            json!({"detail":"**"})
        );
        let malformed = br#"{"detail":"x"y"}"#;
        assert!(redact_evidence(path, malformed.to_vec(), &model, &mut budget).is_err());
        Ok(())
    }

    #[test]
    fn mixed_claude_stream_keeps_diagnostics_and_redacts_each_json_record() -> Result<()> {
        let model = model()?;
        let raw = concat!(
            r#"{"type":"user","message":"worker-test-\u006bey-value"}"#,
            "\n",
            "diagnostic: retrying\n-----BEGIN PRIVATE KEY-----\nprivate-body\n-----END PRIVATE KEY-----\n",
            r#"{"type":"result","message":"worker-test-\u006bey-value"}"#,
            "\n",
        );
        for name in ["agent/claude-code.txt", "worker-output.log"] {
            let output = redact_evidence(
                Path::new(name),
                raw.as_bytes().to_vec(),
                &model,
                &mut EvidenceBudget::default(),
            )?;
            let text = std::str::from_utf8(&output).expect("UTF-8 log");
            assert!(text.contains("diagnostic: retrying") && !text.contains("private-body"));
            let records = text
                .lines()
                .filter(|line| line.starts_with('{'))
                .map(serde_json::from_str::<Value>)
                .collect::<std::result::Result<Vec<_>, _>>()?;
            assert_eq!(records.len(), 2);
            assert_eq!(records[0]["type"], "user");
            assert_eq!(records[1]["type"], "result");
            assert!(
                records
                    .iter()
                    .all(|record| record["message"] == "[REDACTED]")
            );
        }
        Ok(())
    }

    #[test]
    fn failed_rejection_log_preserves_the_cleanup_result() -> Result<()> {
        let parent = tempfile::tempdir()?;
        let root = parent.path().join("request");
        std::fs::create_dir(&root)?;
        std::fs::write(root.join("raw.json"), "private")?;
        let rejected = Error::evidence("invalid_record");
        // A fixed-size writer accepts the prefix, then fails with WriteZero.
        let mut prefix = [0; b"[skill-score]".len()];
        let error = discard_with_log(&root, &rejected, "artifact", None, &mut prefix[..]);
        assert_eq!(&prefix, b"[skill-score]");
        assert!(matches!(error, Error::Runtime(_)));
        assert!(!root.exists());

        // The removed parent cannot be opened to confirm cleanup of this path.
        let child = root.join("child");
        let error = discard_with_log(&child, &rejected, "artifact", None, &mut prefix[..]);
        assert!(matches!(error, Error::UnsafeEvidence { .. }));
        Ok(())
    }

    #[test]
    fn invalid_lines_and_oversized_top_or_nested_json_discard_the_request() -> Result<()> {
        let parent = tempfile::tempdir()?;
        let model = model()?;
        for (name, file, raw, units) in [
            ("wide", "event.json", "[0,0,0,0,0,0]", 6),
            ("nested", "event.json", r#"{"body":"[0,0,0,0]"}"#, 6),
            ("cumulative", "events.jsonl", "[0,0]\n[0,0]\n", 5),
            ("broken", "events.ndjson", "{}\nnot JSON\n", 100),
            ("torn", events::FILE, "{}\n{}", 100),
            ("blank", events::FILE, "{}\n\n", 100),
            ("scalar", events::FILE, "null\n", 100),
            ("over", events::FILE, "{}\n{}\n", 3),
        ] {
            let root = parent.path().join(name);
            std::fs::create_dir(&root)?;
            std::fs::write(root.join(file), raw)?;
            std::fs::write(root.join("sibling.bin"), [0xff])?;
            let budget = EvidenceBudget {
                json: JsonBudget(units),
                ..EvidenceBudget::default()
            };
            assert!(
                sanitize_with_budget(&root, &model, budget).is_err(),
                "{name}"
            );
            assert!(!root.exists(), "{name}");
        }
        Ok(())
    }

    #[test]
    fn compact_export_caps_each_file_and_the_request_including_its_manifest() -> Result<()> {
        let model = model()?;
        let raw = format!(
            "{}{}{}",
            "[".repeat(32),
            "0,".repeat(64) + "1",
            "]".repeat(32)
        );
        let mut budget = EvidenceBudget {
            output_file: raw.len(),
            ..EvidenceBudget::default()
        };
        let path = Path::new("nested.json");
        assert_eq!(
            redact_evidence(path, raw.as_bytes().to_vec(), &model, &mut budget)?,
            raw.as_bytes()
        );
        budget.output_file -= 1;
        assert!(redact_evidence(path, raw.as_bytes().to_vec(), &model, &mut budget).is_err());

        let parent = tempfile::tempdir()?;
        let root = parent.path().join("request");
        std::fs::create_dir(&root)?;
        std::fs::write(root.join(path), &raw)?;
        sanitize_or_discard(&root, &model)?;
        let exact = raw.len() + std::fs::read(root.join("collection-manifest.json"))?.len();
        std::fs::remove_dir_all(&root)?;
        for limit in [exact - 1, exact] {
            std::fs::create_dir(&root)?;
            std::fs::write(root.join(path), &raw)?;
            let budget = EvidenceBudget {
                output_remaining: limit,
                ..EvidenceBudget::default()
            };
            assert_eq!(
                sanitize_with_budget(&root, &model, budget).is_ok(),
                limit == exact
            );
            assert_eq!(root.exists(), limit == exact);
        }
        Ok(())
    }

    #[test]
    fn unredactable_final_bytes_discard_the_whole_request() -> Result<()> {
        let parent = tempfile::tempdir()?;
        let root = parent.path().join("request");
        std::fs::create_dir(&root)?;
        std::fs::write(root.join("raw.json"), br#"{"authorization":"opaque"}"#)?;
        std::fs::write(root.join("other"), "sibling evidence")?;
        // This synthetic credential coincides with the mask introduced during serialization.
        let model = model_with_key("[REDACTED]")?;
        assert!(matches!(
            sanitize_or_discard(&root, &model),
            Err(Error::Runtime(_))
        ));
        assert!(!root.exists());
        assert!(parent.path().is_dir());
        Ok(())
    }

    #[test]
    fn binary_evidence_larger_than_python_limit_has_exact_credentials_removed() -> Result<()> {
        let root = tempfile::tempdir()?;
        let model = model()?;
        let mut bytes = vec![0xff; 17 * 1024 * 1024];
        let secret = b"worker-test-key-value";
        bytes[16 * 1024 * 1024..16 * 1024 * 1024 + secret.len()].copy_from_slice(secret);
        std::fs::write(root.path().join("binary.dat"), &bytes)?;
        sanitize_or_discard(root.path(), &model)?;
        let stored = std::fs::read(root.path().join("binary.dat"))?;
        assert_eq!(stored.len(), bytes.len());
        assert!(!model.contains_secret(&stored));
        let manifest = read_json(&root.path().join("collection-manifest.json"), 65_536)?;
        assert_eq!(
            manifest["files"][0]["collected_sha256"],
            format!("{:x}", Sha256::digest(&bytes))
        );
        Ok(())
    }

    #[test]
    fn credential_names_and_oversized_or_linked_evidence_remove_only_request_root() -> Result<()> {
        let parent = tempfile::tempdir()?;
        let external = parent.path().join("external");
        std::fs::write(&external, "worker-test-key-value")?;
        for name in ["credential", "oversize", "linked", "hardlinked"] {
            let root = parent.path().join(name);
            std::fs::create_dir(&root)?;
            match name {
                "credential" => std::fs::write(root.join("worker-test-key-value"), "data")?,
                "oversize" => {
                    let file = File::create(root.join("too-large"))?;
                    file.set_len(64 * 1024 * 1024 + 1)?;
                }
                "linked" => std::os::unix::fs::symlink(&external, root.join("link"))?,
                _ => std::fs::hard_link(&external, root.join("link"))?,
            }
            let error = sanitize_or_discard(&root, &model()?)
                .err()
                .ok_or_else(|| Error::Runtime("unsafe evidence was accepted".into()))?;
            assert!(!error.to_string().contains("worker-test-key-value"));
            assert!(!root.exists());
            assert_eq!(std::fs::read_to_string(&external)?, "worker-test-key-value");
        }
        Ok(())
    }

    #[test]
    fn later_cleanup_success_does_not_hide_an_earlier_pending_request() -> Result<()> {
        let root = tempfile::tempdir()?;
        let mut runtime = Runtime {
            lease: Lease::fixture(root.path())?,
            python: PathBuf::new(),
            entry: PathBuf::new(),
            image_ids: json!({}),
            inventory: None,
            cleanup_status: "complete".into(),
            resources: vec![
                json!({"request_id":"first"}),
                json!({"request_id":"second"}),
            ],
        };
        runtime.record_cleanup("first", false);
        runtime.record_cleanup("second", true);
        assert_eq!(runtime.cleanup_status, "pending");
        assert_eq!(runtime.resources[0]["cleanup_status"], "pending");
        assert_eq!(runtime.resources[1]["cleanup_status"], "complete");
        Ok(())
    }
    #[test]
    fn unconfirmed_cleanup_discards_raw_evidence_and_retains_private_recovery() -> Result<()> {
        let parent = tempfile::tempdir()?;
        let root = parent.path().join("request");
        std::fs::create_dir(&root)?;
        std::fs::write(root.join("raw"), "worker-test-key-value")?;
        let request = Request {
            id: "pending-test".into(),
            project: "asc-score-pending-test__env".into(),
            input: root.join("input"),
            output: root.join("output"),
        };
        let error = reject_unreclaimed(&root, &request)
            .err()
            .ok_or_else(|| Error::Runtime("unconfirmed evidence accepted".into()))?;
        assert!(!root.exists());
        let message = error.to_string();
        assert!(!message.contains("worker-test-key-value"));
        let record = message
            .split("private recovery=")
            .nth(1)
            .ok_or_else(|| Error::Runtime("recovery path missing".into()))?;
        let path = Path::new(record);
        assert!(!path.starts_with(parent.path()));
        let recovery = read_json(path, 65_536)?;
        assert_eq!(recovery["cleanup_status"], "pending");
        assert_eq!(recovery["evidence_available"], false);
        assert_eq!(recovery["request_id"], "pending-test");
        std::fs::remove_dir_all(
            path.parent()
                .ok_or_else(|| Error::Runtime("recovery parent missing".into()))?,
        )?;
        Ok(())
    }
    fn image_manifest() -> Value {
        json!({"images":[
            {"role":"work","name":"unused-work-tag","id":format!("sha256:{}", "a".repeat(64)),"manifest_id":format!("sha256:{}", "b".repeat(64)),"platform":"linux/amd64"},
            {"role":"egress","name":"unused-egress-tag","id":format!("sha256:{}", "c".repeat(64)),"manifest_id":format!("sha256:{}", "d".repeat(64)),"platform":"linux/amd64"}
        ]})
    }

    fn inspected_image(id: &str) -> String {
        json!([{"Id":id,"Os":"linux","Architecture":"amd64"}]).to_string()
    }

    #[test]
    fn classic_and_containerd_stores_select_only_prebound_immutable_ids() -> Result<()> {
        let manifest = image_manifest();
        for field in ["id", "manifest_id"] {
            let mut queried = Vec::new();
            let selected = resolve_image_ids(&manifest, |candidate| {
                queried.push(candidate.to_owned());
                array(&manifest, "images")
                    .iter()
                    .find(|image| text(image, field) == candidate)
                    .map(|_| inspected_image(candidate))
            })?;
            for image in array(&manifest, "images") {
                assert_eq!(selected[text(image, "role")], image[field]);
            }
            assert!(queried.iter().all(|id| immutable_image_id(id)));
            assert_eq!(queried.len(), if field == "id" { 2 } else { 4 });
        }
        Ok(())
    }

    #[test]
    fn legacy_receipt_selects_only_config_ids() -> Result<()> {
        let mut manifest = image_manifest();
        for image in manifest["images"]
            .as_array_mut()
            .ok_or_else(|| Error::Runtime("missing images".into()))?
        {
            image
                .as_object_mut()
                .ok_or_else(|| Error::Runtime("missing image".into()))?
                .remove("manifest_id");
        }
        let selected = resolve_image_ids(&manifest, |candidate| Some(inspected_image(candidate)))?;
        assert_eq!(selected["work"], manifest["images"][0]["id"]);
        assert_eq!(selected["egress"], manifest["images"][1]["id"]);
        Ok(())
    }

    #[test]
    fn config_lookup_may_resolve_to_its_verified_manifest_id() -> Result<()> {
        let manifest = image_manifest();
        let selected = resolve_image_ids(&manifest, |candidate| {
            array(&manifest, "images")
                .iter()
                .find(|image| text(image, "id") == candidate)
                .map(|image| inspected_image(text(image, "manifest_id")))
        })?;
        assert_eq!(selected["work"], manifest["images"][0]["manifest_id"]);
        assert_eq!(selected["egress"], manifest["images"][1]["manifest_id"]);
        Ok(())
    }

    #[test]
    fn malformed_identity_pairs_fail_before_any_docker_inspection() {
        let original = image_manifest();
        let mut malformed = Vec::new();
        for (field, value) in [
            ("id", "agent-sec:latest"),
            ("manifest_id", "sha256:ABC"),
            ("manifest_id", ""),
            ("platform", "linux/arm64"),
            ("role", "egress"),
        ] {
            let mut manifest = original.clone();
            manifest["images"][0][field] = value.into();
            malformed.push(manifest);
        }
        let mut extra = original.clone();
        extra["images"] = json!([
            original["images"][0],
            original["images"][1],
            original["images"][0]
        ]);
        malformed.push(extra);
        let mut null_identity = original.clone();
        null_identity["images"][0]["manifest_id"] = Value::Null;
        malformed.push(null_identity);
        for manifest in malformed {
            let mut calls = 0;
            assert!(
                resolve_image_ids(&manifest, |_| {
                    calls += 1;
                    None
                })
                .is_err()
            );
            assert_eq!(calls, 0);
        }
    }

    #[test]
    fn inspection_rejects_unknown_cross_role_wrong_platform_and_malformed_results() {
        let manifest = image_manifest();
        for output in [
            inspected_image(&format!("sha256:{}", "e".repeat(64))),
            inspected_image(text(&manifest["images"][1], "id")),
            json!([{"Id":manifest["images"][0]["id"],"Os":"linux","Architecture":"arm64"}])
                .to_string(),
            "[]".into(),
            "not JSON; secret-fixture-value".into(),
        ] {
            let mut calls = 0;
            let error = resolve_image_ids(&manifest, |_| {
                calls += 1;
                Some(output.clone())
            });
            assert!(error.is_err());
            assert_eq!(calls, 1);
            assert!(
                !error
                    .err()
                    .map_or_else(String::new, |error| error.to_string())
                    .contains("secret-fixture-value")
            );
        }
        let mut calls = 0;
        assert!(
            resolve_image_ids(&manifest, |_| {
                calls += 1;
                None
            })
            .is_err()
        );
        assert_eq!(calls, 2);
    }

    #[test]
    fn worker_request_uses_resolved_ids_without_changing_manifest_bindings() -> Result<()> {
        let manifest = image_manifest();
        let original = manifest.clone();
        let image_ids = resolve_image_ids(&manifest, |candidate| {
            array(&manifest, "images")
                .iter()
                .find(|image| text(image, "manifest_id") == candidate)
                .map(|_| inspected_image(candidate))
        })?;
        let root = tempfile::tempdir()?;
        let mut runtime = Runtime {
            lease: Lease::fixture(root.path())?,
            python: PathBuf::new(),
            entry: PathBuf::new(),
            image_ids: image_ids.clone(),
            inventory: None,
            cleanup_status: "complete".into(),
            resources: Vec::new(),
        };
        let model = model()?;
        let cancelled = AtomicBool::new(false);
        let request = runtime.prepare_request(&Invocation {
            operation: "run",
            snapshot: root.path(),
            probe: Some(&json!({"id":"baseline","entry_path":"SKILL.md"})),
            root: root.path(),
            model: &model,
            deadline: Instant::now() + Duration::from_secs(30),
            cancelled: &cancelled,
        })?;
        let bytes = std::fs::read(&request.input)?;
        assert!(!model.contains_secret(&bytes));
        let body: Value = serde_json::from_slice(&bytes)?;
        assert_eq!(body["operation"], "run");
        assert_eq!(body["probe"]["id"], "baseline");
        assert!(body.get("audit").is_none() && body.get("findings").is_none());
        assert_eq!(body["image_ids"], image_ids);
        assert_eq!(body["config"]["docker_image"], image_ids["work"]);
        assert_eq!(manifest, original);
        Ok(())
    }

    #[test]
    fn expired_image_inspection_budget_never_starts_docker() -> Result<()> {
        let deadline = Instant::now()
            .checked_sub(Duration::from_secs(1))
            .ok_or(Error::Deadline)?;
        assert!(
            docker_until(
                &["image".into(), "inspect".into(), "not-an-image".into()],
                deadline
            )
            .is_none()
        );
        Ok(())
    }
}
