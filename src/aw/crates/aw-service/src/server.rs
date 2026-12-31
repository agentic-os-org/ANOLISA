//! Foreground service lifecycle; embedders own signals and the process supervisor.

use crate::{
    deadline,
    endpoint::{self, Endpoint},
    ipc, rejected,
    runtime::{
        limits::{Admission, Connection},
        process::Process,
        Runtime,
    },
    Operation, Request, Response, Result, VERSION,
};
use std::{
    io,
    os::{fd::AsRawFd, unix::net::UnixStream},
    path::{Path, PathBuf},
    sync::{
        atomic::{AtomicBool, Ordering},
        Arc,
    },
    thread::{self, JoinHandle},
    time::{Duration, Instant},
};

const CONTROL_RESERVE: usize = 16;
const SEMANTIC_CONTROL_RESERVE: usize = CONTROL_RESERVE / 2;
mod access;
mod wait;
use access::Surface;

#[cfg(all(test, target_os = "linux"))]
mod tests;

/// A bootstrap configuration and per-instance policies on a private same-user socket.
/// Binding preparation executes trusted local commands with an explicit context.
/// This service does not install native Hooks or implement a sandbox boundary.
pub struct Server {
    semantic: Endpoint,
    endpoint: Endpoint,
    runtime: Arc<Runtime>,
    _package_leases: aw_exec::PackageLeases,
}

impl Server {
    /// Validate configuration and acquire the private endpoint and journal.
    ///
    /// Explicit configured state/socket paths must match this invocation. `auto`
    /// delegates location selection to the launcher. An initialized private state
    /// directory permits recovery of refused service sockets under the owner lock.
    ///
    /// # Errors
    /// Rejects configuration, unsafe state paths, occupied endpoints or failed audit storage.
    pub fn bind(bytes: Vec<u8>, state_dir: impl AsRef<Path>) -> Result<Self> {
        if !cfg!(target_os = "linux") {
            return Err(rejected("linux_required"));
        }
        let executable = std::env::current_exe()?;
        let package_leases = aw_exec::PackageLeases::for_paths([executable.clone()])
            .map_err(|_| rejected("package_reference_unavailable"))?;
        // Removal may have completed before this process acquired its first lock.
        if !std::fs::metadata(executable).is_ok_and(|metadata| metadata.is_file()) {
            return Err(rejected("package_reference_unavailable"));
        }
        let configuration = aw_config::Validator::new()?.parse(&bytes)?;
        let state_dir = state_dir.as_ref();
        let daemon = &configuration.as_value()["spec"]["daemon"];
        let socket = state_dir.join("aw.sock");
        for (field, path) in [("state_dir", state_dir), ("endpoint", socket.as_path())] {
            let configured = daemon[field]
                .as_str()
                .ok_or_else(|| rejected("daemon_path_invalid"))?;
            if configured != "auto" && Path::new(configured) != path {
                return Err(rejected("daemon_path_mismatch"));
            }
        }
        let endpoint = Endpoint::bind(state_dir)?;
        let semantic = endpoint.semantic()?;
        let runtime = Runtime::from_configuration(
            bytes,
            &configuration,
            &state_dir.join("journal"),
            Arc::new(AtomicBool::new(false)),
        )?;
        Ok(Self {
            semantic,
            endpoint,
            runtime,
            _package_leases: package_leases,
        })
    }

    /// Private socket retained until shutdown and removed only if its inode still matches.
    pub fn socket_path(&self) -> PathBuf {
        self.endpoint.socket_path().to_owned()
    }

    /// Narrow socket for authenticated Agent and SDK callbacks and task scopes.
    pub fn semantic_socket_path(&self) -> PathBuf {
        self.semantic.socket_path().to_owned()
    }

    /// Serve until a stop request or the caller's cancellation flag is set.
    ///
    /// Shutdown cancels Provider work, joins every connection/event worker and
    /// retains durable audit data. The caller must not reap this process's children
    /// elsewhere. Filesystem synchronization and executor cleanup are outside hard
    /// real-time guarantees. No signal handlers are installed by the library.
    ///
    /// # Errors
    /// Reports accept, worker or audit failure after attempting owned cleanup.
    pub fn run(self, cancelled: &AtomicBool) -> Result<()> {
        let mut workers: Vec<(Surface, JoinHandle<()>)> = Vec::new();
        let limit = self.runtime.limits.connections;
        let result = (|| {
            while !cancelled.load(Ordering::Acquire)
                && !self.runtime.stopped.load(Ordering::Acquire)
            {
                if !self.runtime.audit.healthy() {
                    return Err(rejected("audit_unavailable"));
                }
                self.runtime.maintain(false)?;
                let mut active = Vec::new();
                let mut semantic_workers = 0;
                let mut failed = false;
                for (surface, worker) in workers.drain(..) {
                    if worker.is_finished() {
                        failed |= worker.join().is_err();
                    } else {
                        if surface == Surface::Semantic {
                            semantic_workers += 1;
                        }
                        active.push((surface, worker));
                    }
                }
                workers = active;
                if failed {
                    return Err(rejected("connection_worker_failed"));
                }
                let mut accepted = false;
                for (endpoint, surface) in [
                    (&self.endpoint, Surface::Management),
                    (&self.semantic, Surface::Semantic),
                ] {
                    match endpoint.listener().accept() {
                        Ok((stream, _)) => {
                            accepted = true;
                            // Semantic cleanup needs room to decode its first frame.
                            // Keep half the reserve beyond the reach of slow semantic peers.
                            if workers.len() >= limit + CONTROL_RESERVE
                                || (surface == Surface::Semantic
                                    && semantic_workers >= limit + SEMANTIC_CONTROL_RESERVE)
                            {
                                self.runtime.overload("connection_limit");
                                continue;
                            }
                            let Ok(peer) = endpoint::peer_credentials(&stream) else {
                                continue;
                            };
                            // Pin the connecting process before reading a potentially slow frame.
                            let process = Process::read(peer.pid as u32).ok();
                            let runtime = Arc::clone(&self.runtime);
                            let connection = runtime.resources.connections.track(stream)?;
                            let worker =
                                thread::Builder::new()
                                    .name("aw-rpc".into())
                                    .spawn(move || {
                                        serve_connection(
                                            connection, runtime, peer, process, surface,
                                        )
                                    })?;
                            workers.push((surface, worker));
                            if surface == Surface::Semantic {
                                semantic_workers += 1;
                            }
                        }
                        Err(error)
                            if matches!(
                                error.kind(),
                                io::ErrorKind::WouldBlock | io::ErrorKind::Interrupted
                            ) => {}
                        Err(error) => return Err(error.into()),
                    }
                }
                if !accepted {
                    wait::idle(
                        [
                            self.endpoint.listener().as_raw_fd(),
                            self.semantic.listener().as_raw_fd(),
                        ],
                        &self.runtime,
                    )?;
                }
            }
            Ok(())
        })();
        // First cancel existing work, then join RPC handlers that might still be preparing.
        self.runtime.stopped.store(true, Ordering::Release);
        let readers = self.runtime.resources.connections.stop_readers();
        let shutdown = self.runtime.maintain(true);
        let mut failed = false;
        for (_, worker) in workers {
            failed |= worker.join().is_err();
        }
        let final_shutdown = self.runtime.maintain(true);
        result?;
        readers?;
        shutdown?;
        final_shutdown?;
        if failed {
            return Err(rejected("connection_worker_failed"));
        }
        if !self.runtime.audit.healthy() {
            return Err(rejected("audit_unavailable"));
        }
        Ok(())
    }
}

fn serve_connection(
    connection: Connection,
    runtime: Arc<Runtime>,
    peer: libc::ucred,
    process: Option<Process>,
    surface: Surface,
) {
    let stream = connection.stream();
    // A legal request may fill the whole frame. Each received byte
    // resets the initial stall budget so only idle connections are shed,
    // while the total window still matches the protocol's call deadline cap.
    let stall = Duration::from_secs(1);
    let limit = Instant::now() + deadline::MAX_BUDGET;
    let Ok(frame) = ipc::read_initial_frame(stream, stall, limit) else {
        return;
    };
    let Ok(request) = ipc::decode::<Request>(&frame) else {
        reject_malformed(&connection, &runtime, Instant::now() + stall);
        return;
    };
    let deadline = deadline::decode(request.deadline_ns);
    let expires = deadline
        .as_ref()
        .copied()
        .unwrap_or_else(|_| Instant::now() + stall);
    let binding = matches!(
        &request.operation,
        Operation::Bind { .. }
            | Operation::OpenScope { .. }
            | Operation::Registration {
                command: crate::RegistrationCommand::Register { .. }
                    | crate::RegistrationCommand::RegisterNative { .. }
                    | crate::RegistrationCommand::RegisterSdk { .. }
            }
    );
    let result = (|| {
        surface.admit(&runtime, &request.operation, process.as_ref())?;
        let kind = match &request.operation {
            Operation::SdkCallback { close: false, .. } => Admission::SdkCallback,
            Operation::Status
            | Operation::SdkControl { .. }
            | Operation::SdkCallback { close: true, .. }
            | Operation::Stop
            | Operation::ReleaseInstance { .. }
            | Operation::Unbind { .. }
            | Operation::CloseEvent { .. }
            | Operation::CloseHookEvent { .. }
            | Operation::CloseInputEvent { .. }
            | Operation::SessionHook { finish: true, .. }
            | Operation::FinishInvocation { .. }
            | Operation::CheckScope { .. }
            | Operation::Registration {
                command:
                    crate::RegistrationCommand::Query { .. }
                    | crate::RegistrationCommand::Release { .. },
            } => Admission::Control,
            _ => Admission::Ordinary,
        };
        if !connection.admit(kind, runtime.limits.connections)? {
            return Err(runtime.overload("connection_limit"));
        }
        if matches!(&request.operation, Operation::UpdatePolicy { .. }) {
            return prepare_connected(stream, &runtime, request, expires, peer, process.as_ref());
        }
        let deadline = request.admit(&runtime.identity)?;
        if surface == Surface::Semantic && matches!(request.operation, Operation::Status) {
            return Ok(access::discovery());
        }
        runtime.authorize_registration_peer(&request.operation, process.as_ref())?;
        if binding {
            prepare_connected(stream, &runtime, request, deadline, peer, process.as_ref())
        } else if let Operation::SessionHook {
            instance_id,
            key,
            finish,
        } = request.operation
        {
            runtime.session_hook(
                &instance_id,
                key,
                finish,
                process
                    .as_ref()
                    .ok_or_else(|| rejected("registration_peer_mismatch"))?,
                deadline,
            )
        } else if let Operation::SdkControl { command } = request.operation {
            runtime.sdk_control(
                command,
                process
                    .as_ref()
                    .ok_or_else(|| rejected("registration_peer_mismatch"))?,
                deadline,
            )
        } else if let Operation::Registration { command } = request.operation {
            runtime.registration(
                command,
                process
                    .as_ref()
                    .ok_or_else(|| rejected("registration_peer_mismatch"))?,
                deadline,
                &runtime.stopped,
            )
        } else {
            runtime.handle_connected(
                request.operation,
                deadline,
                &runtime.stopped,
                Some(&connection),
                process.as_ref(),
            )
        }
    })();
    let (result, error, audit_key) = match result {
        Ok(value) => (Some(value), None, None),
        Err(crate::Error::Rejected(code)) => (None, Some(code), None),
        Err(crate::Error::Attempt { code, audit_key }) => (None, Some(code), Some(audit_key)),
        Err(_) => (None, Some("service_failure".into()), None),
    };
    let response = Response {
        api_version: VERSION.into(),
        identity: runtime.identity.clone(),
        result,
        error,
        audit_key,
    };
    let write = connection.begin_reply().and_then(|()| {
        ipc::write_releasing(stream, &response, expires, |pending| {
            connection.send_reply(pending)
        })
    });
    // Failed or expired writes also return their slot before binding cleanup.
    drop(connection);
    if write.is_err() {
        if let Some(pending) = response
            .result
            .as_ref()
            .filter(|v| v.get("approval_pending").is_some())
        {
            if let Some(event_id) = pending["event_id"].as_str() {
                runtime.cancel_undelivered_approval(event_id);
            }
        }
    }
    if write.is_err() && binding {
        if let Some(instance_id) = response
            .result
            .as_ref()
            .and_then(|value| value["instance_id"].as_str())
        {
            let _ = runtime.handle(
                Operation::Unbind {
                    instance_id: instance_id.into(),
                },
                Instant::now() + Duration::from_secs(1),
                &runtime.stopped,
            );
        }
    }
}

/// A complete, bounded frame that does not decode (an integer outside i64/u64,
/// a non-finite number, a lone surrogate or a protocol mismatch) is caller
/// input, not a lost peer. Answer it with the stable input error the SDKs
/// already treat as "rejected before an event opened", so one bad payload does
/// not look like connection loss and retire the caller's registration.
/// Oversized prefixes, short reads and stalls still close without a reply.
fn reject_malformed(connection: &Connection, runtime: &Runtime, expires: Instant) {
    let response = Response {
        api_version: VERSION.into(),
        identity: runtime.identity.clone(),
        result: None,
        error: Some("sdk_input_invalid".into()),
        audit_key: None,
    };
    let _ = connection.begin_reply().and_then(|()| {
        ipc::write_releasing(connection.stream(), &response, expires, |pending| {
            connection.send_reply(pending)
        })
    });
}

fn prepare_connected(
    stream: &UnixStream,
    runtime: &Arc<Runtime>,
    request: Request,
    deadline: Instant,
    peer: libc::ucred,
    process: Option<&Process>,
) -> Result<serde_json::Value> {
    let cancelled = Arc::new(AtomicBool::new(false));
    thread::scope(|scope| {
        let (completed, completion) = UnixStream::pair()?;
        let preparation_cancelled = Arc::clone(&cancelled);
        let worker = thread::Builder::new()
            .name("aw-prepare".into())
            .spawn_scoped(scope, move || {
                // Closing this endpoint wakes the monitor on success, error or panic.
                let _completion = completion;
                if matches!(&request.operation, Operation::UpdatePolicy { .. }) {
                    runtime.update_policy(&request, (peer.uid, peer.pid), &preparation_cancelled)
                } else if let Operation::Registration { command } = request.operation {
                    runtime.registration(
                        command,
                        process.ok_or_else(|| rejected("registration_peer_mismatch"))?,
                        deadline,
                        &preparation_cancelled,
                    )
                } else {
                    runtime.authorize_registration_peer(&request.operation, process)?;
                    runtime.handle(request.operation, deadline, &preparation_cancelled)
                }
            })?;
        while !worker.is_finished() {
            let mut sockets = [
                libc::pollfd {
                    fd: stream.as_raw_fd(),
                    events: libc::POLLRDHUP,
                    revents: 0,
                },
                libc::pollfd {
                    fd: completed.as_raw_fd(),
                    events: libc::POLLIN,
                    revents: 0,
                },
            ];
            // SAFETY: both socket descriptors remain live throughout poll.
            let result = unsafe { libc::poll(sockets.as_mut_ptr(), 2, 20) };
            if runtime.stopped.load(Ordering::Acquire)
                || Instant::now() >= deadline
                || sockets[0].revents
                    & (libc::POLLRDHUP | libc::POLLHUP | libc::POLLERR | libc::POLLNVAL)
                    != 0
                || (result < 0 && io::Error::last_os_error().kind() != io::ErrorKind::Interrupted)
            {
                cancelled.store(true, Ordering::Release);
                break;
            }
            if sockets[1].revents != 0 {
                break;
            }
        }
        worker
            .join()
            .map_err(|_| rejected("binding_worker_failed"))?
    })
}
