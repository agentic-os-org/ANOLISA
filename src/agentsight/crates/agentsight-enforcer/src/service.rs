//! Unix-domain socket service for the enforcement protocol.

use std::collections::HashMap;
use std::fs;
use std::io::BufReader;
use std::os::fd::AsRawFd;
use std::os::unix::fs::FileTypeExt;
use std::os::unix::fs::PermissionsExt;
use std::os::unix::net::{UnixListener, UnixStream};
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::sync::mpsc::{Receiver, RecvTimeoutError};
use std::sync::{Arc, Mutex, MutexGuard};
use std::thread;
use std::time::Duration;

use agentsight_enforcement_protocol::{
    Command, PROTOCOL_VERSION, ProtocolError, RemoteError, ReplaceOutcome, ReplacePolicy, Request,
    Response, ResponseBody, read_frame, write_frame,
};
use thiserror::Error;
use uuid::Uuid;

use crate::{BackendError, EnforcementBackend, SubscriberClass};

const REQUIRED_SUBSCRIPTION_UNAVAILABLE: &str = "required_subscription_unavailable";

/// Failures while binding or serving the local protocol socket.
#[derive(Debug, Error)]
pub enum ServiceError {
    /// Socket or filesystem setup failed.
    #[error("enforcer service I/O failed: {0}")]
    Io(#[from] std::io::Error),
    /// Backend cleanup failed during controlled shutdown.
    #[error("enforcer backend shutdown failed: {0}")]
    Backend(#[from] BackendError),
}

/// Local UDS server around one enforcement backend.
pub struct EnforcerService<B: EnforcementBackend> {
    listener: UnixListener,
    backend: Arc<B>,
    socket_path: PathBuf,
    allowed_gid: Option<u32>,
    trusted_uid: Option<u32>,
}

#[derive(Default)]
struct RequiredSubscriptions {
    current: Mutex<Option<RequiredSubscription>>,
    /// Tracks the latest active registration generation per `subscription_id`
    /// so cleanup from a superseded connection never unsubscribes a replacement.
    generations: Mutex<HashMap<Uuid, u64>>,
    next_generation: AtomicU64,
}

struct RequiredSubscription {
    id: Uuid,
    generation: u64,
    stream: UnixStream,
}

// 显式可信UID入口限制到8个并发请求；连接退出或panic时也归还预算。
struct ConnectionPermit(Option<Arc<AtomicU64>>);
impl Drop for ConnectionPermit {
    fn drop(&mut self) {
        if let Some(count) = &self.0 {
            count.fetch_sub(1, Ordering::AcqRel);
        }
    }
}

impl<B: EnforcementBackend> EnforcerService<B> {
    /// Binds a mode-0660 socket at `socket_path`.
    ///
    /// # Errors
    ///
    /// Returns an I/O error when the socket cannot be bound, permissioned, or
    /// switched to non-blocking accept mode.
    pub fn bind(
        socket_path: impl AsRef<Path>,
        backend: Arc<B>,
        allowed_gid: Option<u32>,
    ) -> Result<Self, ServiceError> {
        let socket_path = socket_path.as_ref().to_path_buf();
        prepare_socket_path(&socket_path)?;
        let listener = UnixListener::bind(&socket_path)?;
        fs::set_permissions(&socket_path, fs::Permissions::from_mode(0o660))?;
        listener.set_nonblocking(true)?;
        Ok(Self {
            listener,
            backend,
            socket_path,
            allowed_gid,
            trusted_uid: None,
        })
    }

    /// 限制到明确配置的调用UID；旧PID部署不调用此方法，保持原有授权语义。
    pub fn with_trusted_uid(mut self, uid: u32) -> Self {
        self.trusted_uid = Some(uid);
        self
    }

    /// Accepts connections until `stop` is set.
    ///
    /// # Errors
    ///
    /// Returns an I/O error when accepting a connection fails for a reason
    /// other than the non-blocking listener having no pending client or a
    /// transient, peer-driven failure such as descriptor exhaustion.
    pub fn serve_until(self, stop: &AtomicBool) -> Result<(), ServiceError> {
        let required_subscriptions = Arc::new(RequiredSubscriptions::default());
        let connections = Arc::new(AtomicU64::new(0));
        while !stop.load(Ordering::Acquire) {
            match self.listener.accept() {
                Ok((mut stream, _)) => {
                    let permit = if self.trusted_uid.is_some() {
                        stream.set_read_timeout(Some(Duration::from_secs(5)))?;
                        stream.set_write_timeout(Some(Duration::from_secs(5)))?;
                        if connections
                            .fetch_update(Ordering::AcqRel, Ordering::Acquire, |count| {
                                (count < 8).then_some(count + 1)
                            })
                            .is_err()
                        {
                            let _ = write_frame(
                                &mut stream,
                                &error_response(
                                    Uuid::nil(),
                                    "capacity_exceeded",
                                    "concurrent request budget exceeded",
                                ),
                            );
                            continue;
                        }
                        ConnectionPermit(Some(Arc::clone(&connections)))
                    } else {
                        ConnectionPermit(None)
                    };
                    let backend = Arc::clone(&self.backend);
                    let required_subscriptions = Arc::clone(&required_subscriptions);
                    let allowed_gid = self.allowed_gid;
                    let trusted_uid = self.trusted_uid;
                    thread::spawn(move || {
                        let _permit = permit;
                        if let Err(error) = handle_connection(
                            stream,
                            backend,
                            required_subscriptions,
                            allowed_gid,
                            trusted_uid,
                        ) {
                            log::error!("agentsight-enforcer connection failed: {error}");
                        }
                    });
                }
                Err(error) if error.kind() == std::io::ErrorKind::WouldBlock => {
                    thread::sleep(Duration::from_millis(10));
                }
                Err(error) if is_transient_accept_error(&error) => {
                    log::warn!("agentsight-enforcer accept failed; retrying: {error}");
                    thread::sleep(Duration::from_millis(100));
                }
                Err(error) => return Err(ServiceError::Io(error)),
            }
        }
        self.backend.shutdown()?;
        Ok(())
    }
}

/// Reports accept failures caused by peer behavior rather than a broken
/// listener.
///
/// Every accepted connection holds a descriptor until its handler thread
/// finishes, so a peer that keeps enough sockets open drives `accept(2)`
/// into `EMFILE`/`ENFILE`. Aborting the daemon on those errors would tear
/// down every active binding, so the service logs and retries instead.
fn is_transient_accept_error(error: &std::io::Error) -> bool {
    matches!(
        error.raw_os_error(),
        Some(
            libc::EMFILE
                | libc::ENFILE
                | libc::ENOMEM
                | libc::ENOBUFS
                | libc::ECONNABORTED
                | libc::EINTR
        )
    )
}

fn prepare_socket_path(socket_path: &Path) -> Result<(), std::io::Error> {
    let metadata = match fs::symlink_metadata(socket_path) {
        Ok(metadata) => metadata,
        Err(error) if error.kind() == std::io::ErrorKind::NotFound => return Ok(()),
        Err(error) => return Err(error),
    };
    if !metadata.file_type().is_socket() {
        return Err(std::io::Error::new(
            std::io::ErrorKind::AddrInUse,
            format!("refusing to replace non-socket path {socket_path:?}"),
        ));
    }
    match UnixStream::connect(socket_path) {
        Ok(_) => Err(std::io::Error::new(
            std::io::ErrorKind::AddrInUse,
            format!("enforcer is already listening at {socket_path:?}"),
        )),
        Err(error) if error.kind() == std::io::ErrorKind::ConnectionRefused => {
            fs::remove_file(socket_path)
        }
        Err(error) if error.kind() == std::io::ErrorKind::NotFound => Ok(()),
        Err(error) => Err(error),
    }
}

impl RequiredSubscriptions {
    fn begin<B: EnforcementBackend>(
        &self,
        backend: &B,
        id: Uuid,
        class: SubscriberClass,
        stream: &UnixStream,
    ) -> Result<
        (
            u64,
            Receiver<agentsight_enforcement_protocol::ViolationEvent>,
        ),
        std::io::Error,
    > {
        let cloned_stream = if class == SubscriberClass::Required {
            Some(stream.try_clone()?)
        } else {
            None
        };
        let generation = self.next_generation.fetch_add(1, Ordering::Relaxed) + 1;
        let mut generations = self.generations();
        generations.insert(id, generation);
        let receiver = backend.subscribe(id, class);
        if let Some(cloned_stream) = cloned_stream {
            let previous = self.current().replace(RequiredSubscription {
                id,
                generation,
                stream: cloned_stream,
            });
            if let Some(previous) = previous
                && previous.id != id
                && generations.get(&previous.id).copied() == Some(previous.generation)
            {
                generations.remove(&previous.id);
                backend.unsubscribe(previous.id);
            }
        }
        Ok((generation, receiver))
    }

    fn finish<B: EnforcementBackend>(
        &self,
        backend: &B,
        id: Uuid,
        generation: u64,
        class: SubscriberClass,
    ) {
        {
            let mut generations = self.generations();
            if generations.get(&id).copied() == Some(generation) {
                generations.remove(&id);
                backend.unsubscribe(id);
            }
        }
        if class == SubscriberClass::Required {
            self.remove_if_current(id, generation);
        }
    }

    fn remove_if_current(&self, id: Uuid, generation: u64) {
        let mut current = self.current();
        if current
            .as_ref()
            .is_some_and(|entry| entry.id == id && entry.generation == generation)
        {
            *current = None;
        }
    }

    fn is_current(&self, id: Uuid, generation: u64) -> bool {
        self.current()
            .as_ref()
            .is_some_and(|entry| entry.id == id && entry.generation == generation)
    }

    fn generations(&self) -> MutexGuard<'_, HashMap<Uuid, u64>> {
        self.generations
            .lock()
            .unwrap_or_else(std::sync::PoisonError::into_inner)
    }

    #[cfg(test)]
    fn install(&self, id: Uuid, stream: &UnixStream) -> Result<Option<Uuid>, std::io::Error> {
        let generation = self.next_generation.fetch_add(1, Ordering::Relaxed) + 1;
        let replacement = RequiredSubscription {
            id,
            generation,
            stream: stream.try_clone()?,
        };
        Ok(self
            .current()
            .replace(replacement)
            .map(|previous| previous.id))
    }

    fn with_current<T>(
        &self,
        id: Uuid,
        operation: impl FnOnce() -> Result<T, BackendError>,
        rollback: impl FnOnce(&T) -> Result<(), BackendError>,
    ) -> Result<T, RemoteError> {
        let mut current = self.current();
        let Some(entry) = current.as_ref() else {
            return Err(required_subscription_error(
                "required violation subscription is not connected",
            ));
        };
        if entry.id != id {
            return Err(required_subscription_error(
                "required violation subscription lease is stale",
            ));
        }
        match peer_is_connected(&entry.stream) {
            Ok(true) => {}
            Ok(false) => {
                *current = None;
                return Err(required_subscription_error(
                    "required violation subscription disconnected",
                ));
            }
            Err(error) => {
                *current = None;
                return Err(required_subscription_error(&format!(
                    "check required violation subscription: {error}"
                )));
            }
        }
        let result = operation().map_err(remote_backend_error);
        if result.is_ok() {
            let lease_failure = match peer_is_connected(&entry.stream) {
                Ok(true) => None,
                Ok(false) => Some(
                    "required violation subscription disconnected during policy apply".to_string(),
                ),
                Err(error) => Some(format!(
                    "recheck required violation subscription after policy apply: {error}"
                )),
            };
            if let Some(mut message) = lease_failure {
                if let Some(value) = result.as_ref().ok()
                    && let Err(error) = rollback(value)
                {
                    message.push_str(&format!("; policy rollback failed: {error}"));
                }
                *current = None;
                return Err(required_subscription_error(&message));
            }
        }
        drop(current);
        result
    }

    fn serialize_backend_operation<T>(
        &self,
        operation: impl FnOnce() -> Result<T, BackendError>,
    ) -> Result<T, BackendError> {
        let current = self.current();
        let result = operation();
        drop(current);
        result
    }

    fn combine_health(
        &self,
        mut health: agentsight_enforcement_protocol::HealthStatus,
    ) -> agentsight_enforcement_protocol::HealthStatus {
        let message = {
            let mut current = self.current();
            match current.as_ref() {
                None => Some("required violation subscription is not connected".to_string()),
                Some(entry) => match peer_is_connected(&entry.stream) {
                    Ok(true) => None,
                    Ok(false) => {
                        *current = None;
                        Some("required violation subscription disconnected".to_string())
                    }
                    Err(error) => {
                        *current = None;
                        Some(format!("check required violation subscription: {error}"))
                    }
                },
            }
        };
        let Some(message) = message else {
            return health;
        };
        health.ready = false;
        health.message = Some(match health.message.take() {
            Some(backend) if !backend.is_empty() && backend != message => {
                format!("{backend}; {message}")
            }
            Some(backend) if !backend.is_empty() => backend,
            _ => message,
        });
        health
    }

    fn current(&self) -> MutexGuard<'_, Option<RequiredSubscription>> {
        self.current
            .lock()
            .unwrap_or_else(std::sync::PoisonError::into_inner)
    }
}

fn peer_is_connected(stream: &UnixStream) -> Result<bool, std::io::Error> {
    loop {
        let mut pollfd = libc::pollfd {
            fd: stream.as_raw_fd(),
            events: libc::POLLIN,
            revents: 0,
        };
        // SAFETY: `pollfd` points to one initialized descriptor for this call.
        let result = unsafe { libc::poll(&mut pollfd, 1, 0) };
        if result == 0 {
            return Ok(true);
        }
        if result < 0 {
            let error = std::io::Error::last_os_error();
            if error.kind() == std::io::ErrorKind::Interrupted {
                continue;
            }
            return Err(error);
        }
        if pollfd.revents & (libc::POLLERR | libc::POLLHUP | libc::POLLNVAL) != 0 {
            return Ok(false);
        }
        if pollfd.revents & libc::POLLIN == 0 {
            return Ok(true);
        }
        let mut byte = [0_u8; 1];
        // SAFETY: the socket FD is valid and the one-byte buffer is writable
        // for the supplied length; MSG_PEEK leaves stream contents untouched.
        let result = unsafe {
            libc::recv(
                stream.as_raw_fd(),
                byte.as_mut_ptr().cast(),
                byte.len(),
                libc::MSG_PEEK | libc::MSG_DONTWAIT,
            )
        };
        if result == 0 {
            return Ok(false);
        }
        if result > 0 {
            return Ok(true);
        }
        let error = std::io::Error::last_os_error();
        return if error.kind() == std::io::ErrorKind::WouldBlock {
            Ok(true)
        } else {
            Err(error)
        };
    }
}

impl<B: EnforcementBackend> Drop for EnforcerService<B> {
    fn drop(&mut self) {
        if let Err(error) = fs::remove_file(&self.socket_path)
            && error.kind() != std::io::ErrorKind::NotFound
        {
            log::warn!("agentsight-enforcer could not remove socket: {error}");
        }
    }
}

fn handle_connection<B: EnforcementBackend>(
    mut stream: UnixStream,
    backend: Arc<B>,
    required_subscriptions: Arc<RequiredSubscriptions>,
    allowed_gid: Option<u32>,
    trusted_uid: Option<u32>,
) -> Result<(), ProtocolError> {
    if !peer_is_authorized(&stream, allowed_gid, trusted_uid)? {
        return write_frame(
            &mut stream,
            &error_response(uuid::Uuid::nil(), "unauthorized", "peer is not authorized"),
        );
    }

    let request = match read_frame::<_, Request>(&mut BufReader::new(&stream)) {
        Ok(Some(request)) => request,
        Ok(None) => return Ok(()),
        Err(error) => {
            write_frame(
                &mut stream,
                &error_response(uuid::Uuid::nil(), "invalid_frame", &error.to_string()),
            )?;
            return Ok(());
        }
    };

    if !matches!(request.command, Command::Cgroup(_)) && !backend.supports_pid_commands() {
        return write_frame(
            &mut stream,
            &error_response(
                request.request_id,
                "unsupported_environment",
                "cgroup-only worker accepts only cgroup commands",
            ),
        );
    }

    let command = match request.command {
        Command::SubscribeViolations { subscription_id } => {
            return serve_subscription(
                stream,
                backend,
                required_subscriptions,
                request.request_id,
                subscription_id,
                SubscriberClass::BestEffort,
            );
        }
        Command::SubscribeRequiredViolations { subscription_id } => {
            return serve_subscription(
                stream,
                backend,
                required_subscriptions,
                request.request_id,
                subscription_id,
                SubscriberClass::Required,
            );
        }
        Command::SubscribeSecurityEvents => {
            let receiver = backend.subscribe_security_events();
            if write_frame(
                &mut stream,
                &success_response(request.request_id, ResponseBody::Subscribed),
            )
            .is_err()
            {
                // A peer that disappears before its acknowledgement can be
                // written already received queued frames (for example the
                // evidence-loss recovery frame); count them as lost like the
                // per-event write failure below does.
                let queued_events = receiver
                    .try_iter()
                    .fold(0_u64, |count, _| count.saturating_add(1));
                backend.record_security_delivery_loss(queued_events);
                return Ok(());
            }
            while let Ok(event) = receiver.recv() {
                if write_frame(
                    &mut stream,
                    &success_response(request.request_id, ResponseBody::SecurityEvent(event)),
                )
                .is_err()
                {
                    let queued_events = receiver
                        .try_iter()
                        .fold(0_u64, |count, _| count.saturating_add(1));
                    backend.record_security_delivery_loss(queued_events.saturating_add(1));
                    return Ok(());
                }
            }
            return Ok(());
        }
        command => command,
    };

    let result = dispatch(&*backend, &required_subscriptions, command);
    write_frame(
        &mut stream,
        &Response {
            protocol_version: PROTOCOL_VERSION,
            request_id: request.request_id,
            result,
        },
    )
}

fn serve_subscription<B: EnforcementBackend>(
    mut stream: UnixStream,
    backend: Arc<B>,
    required_subscriptions: Arc<RequiredSubscriptions>,
    request_id: Uuid,
    subscription_id: Uuid,
    class: SubscriberClass,
) -> Result<(), ProtocolError> {
    let (generation, receiver) =
        required_subscriptions.begin(&*backend, subscription_id, class, &stream)?;

    let result = stream_subscription(
        &mut stream,
        &receiver,
        &required_subscriptions,
        request_id,
        subscription_id,
        generation,
        class,
    );
    if class == SubscriberClass::Required {
        let queued_events = receiver
            .try_iter()
            .fold(0_u64, |count, _| count.saturating_add(1));
        let failed_write = result.as_ref().copied().unwrap_or(0);
        backend.record_required_delivery_loss(queued_events.saturating_add(failed_write));
    }
    required_subscriptions.finish(&*backend, subscription_id, generation, class);
    result.map(|_| ())
}

fn stream_subscription(
    stream: &mut UnixStream,
    receiver: &Receiver<agentsight_enforcement_protocol::ViolationEvent>,
    required_subscriptions: &RequiredSubscriptions,
    request_id: Uuid,
    subscription_id: Uuid,
    generation: u64,
    class: SubscriberClass,
) -> Result<u64, ProtocolError> {
    write_frame(
        stream,
        &success_response(request_id, ResponseBody::Subscribed),
    )?;
    loop {
        if class == SubscriberClass::Required
            && !required_subscriptions.is_current(subscription_id, generation)
        {
            return Ok(0);
        }
        match receiver.recv_timeout(Duration::from_millis(50)) {
            Ok(event) => {
                if !peer_is_connected(stream)?
                    || (class == SubscriberClass::Required
                        && !required_subscriptions.is_current(subscription_id, generation))
                {
                    return Ok(u64::from(class == SubscriberClass::Required));
                }
                if write_frame(
                    stream,
                    &success_response(request_id, ResponseBody::Violation(event)),
                )
                .is_err()
                {
                    return Ok(u64::from(class == SubscriberClass::Required));
                }
            }
            Err(RecvTimeoutError::Timeout) => {
                if !peer_is_connected(stream)? {
                    return Ok(0);
                }
            }
            Err(RecvTimeoutError::Disconnected) => return Ok(0),
        }
    }
}

fn dispatch<B: EnforcementBackend>(
    backend: &B,
    required_subscriptions: &RequiredSubscriptions,
    command: Command,
) -> Result<ResponseBody, RemoteError> {
    match command {
        Command::Cgroup(request) => {
            request.validate().map_err(|error| RemoteError {
                code: match error {
                    agentsight_enforcement_protocol::CgroupControlError::UnsupportedVersion(_) => {
                        "unsupported_protocol"
                    }
                    agentsight_enforcement_protocol::CgroupControlError::InvalidRequest(_) => {
                        "invalid_request"
                    }
                }
                .into(),
                message: error.to_string(),
            })?;
            backend.cgroup(request).map(ResponseBody::Cgroup)
        }
        Command::Health => backend
            .health()
            .map(|health| ResponseBody::Health(required_subscriptions.combine_health(health)))
            .map_err(remote_backend_error),
        Command::ApplyPolicy(_) => Err(required_subscription_error(
            "policy apply requires a live required subscription lease",
        )),
        Command::ApplyPolicyLeased {
            request,
            required_subscription_id,
        } => {
            let binding_id = request.binding_id;
            required_subscriptions
                .with_current(
                    required_subscription_id,
                    || {
                        let already_present = backend
                            .bindings()?
                            .iter()
                            .any(|binding| binding.request.binding_id == binding_id);
                        backend
                            .apply(request)
                            .map(|binding| (binding, !already_present))
                    },
                    |(binding, created)| {
                        if *created {
                            backend.detach(binding.request.binding_id)
                        } else {
                            Ok(())
                        }
                    },
                )
                .map(|(binding, _)| ResponseBody::Applied(binding))
        }
        Command::ApplyCredentialPolicy(_) => Err(required_subscription_error(
            "credential policy apply requires a live required subscription lease",
        )),
        Command::ApplyCredentialPolicyLeased {
            request,
            required_subscription_id,
        } => {
            let binding_id = request.binding_id;
            required_subscriptions
                .with_current(
                    required_subscription_id,
                    || {
                        let already_present = backend
                            .bindings()?
                            .iter()
                            .any(|binding| binding.request.binding_id == binding_id);
                        backend
                            .apply_credential_policy(request)
                            .map(|binding| (binding, !already_present))
                    },
                    |(binding, created)| {
                        if *created {
                            backend.detach(binding.request.binding_id)
                        } else {
                            Ok(())
                        }
                    },
                )
                .map(|(binding, _)| ResponseBody::Applied(binding))
        }
        Command::ReplacePolicy(_) => Err(required_subscription_error(
            "policy replacement requires a live required subscription lease",
        )),
        Command::ReplacePolicyLeased {
            request,
            required_subscription_id,
        } => {
            let rollback_request = request.clone();
            required_subscriptions
                .with_current(
                    required_subscription_id,
                    || backend.replace(request),
                    |outcome| rollback_replacement(backend, &rollback_request, outcome),
                )
                .map(ResponseBody::Replaced)
        }
        Command::DetachAgent { binding_id } => {
            required_subscriptions
                .serialize_backend_operation(|| backend.detach(binding_id))
                .map_err(remote_backend_error)?;
            Ok(ResponseBody::Detached)
        }
        Command::ListBindings => backend
            .bindings()
            .map(ResponseBody::Bindings)
            .map_err(remote_backend_error),
        Command::SubscribeViolations { .. } | Command::SubscribeRequiredViolations { .. } => {
            Ok(ResponseBody::Subscribed)
        }
        Command::SubscribeSecurityEvents => Ok(ResponseBody::Subscribed),
    }
}

fn rollback_replacement<B: EnforcementBackend>(
    backend: &B,
    request: &ReplacePolicy,
    outcome: &ReplaceOutcome,
) -> Result<(), BackendError> {
    let ReplaceOutcome::Applied(target) = outcome else {
        return if matches!(outcome, ReplaceOutcome::Indeterminate { .. }) {
            Err(BackendError::KernelFailure(
                "replacement ownership is indeterminate".into(),
            ))
        } else {
            Ok(())
        };
    };
    let reverse = request.reverse(target.clone());
    let expected = reverse.clone();
    match backend.replace(reverse)? {
        ReplaceOutcome::Applied(restored)
            if expected.validate_acknowledgement(&restored).is_ok() =>
        {
            Ok(())
        }
        _ => Err(BackendError::KernelFailure(
            "replacement rollback could not restore the source".into(),
        )),
    }
}

fn success_response(request_id: uuid::Uuid, body: ResponseBody) -> Response {
    Response {
        protocol_version: PROTOCOL_VERSION,
        request_id,
        result: Ok(body),
    }
}

fn error_response(request_id: uuid::Uuid, code: &str, message: &str) -> Response {
    Response {
        protocol_version: PROTOCOL_VERSION,
        request_id,
        result: Err(RemoteError {
            code: code.into(),
            message: message.into(),
        }),
    }
}

fn required_subscription_error(message: &str) -> RemoteError {
    RemoteError {
        code: REQUIRED_SUBSCRIPTION_UNAVAILABLE.into(),
        message: message.into(),
    }
}

fn remote_backend_error(error: BackendError) -> RemoteError {
    let code = match &error {
        BackendError::BindingConflict(_) => "binding_conflict",
        BackendError::MissingBinding(_) => "missing_binding",
        BackendError::StaleProcess { .. } => "stale_process",
        BackendError::CompileFailure(_) => "compile_failure",
        BackendError::KernelFailure(_) => "kernel_failure",
        BackendError::PreexistingWritableMap { .. } => "preexisting_writable_map",
        BackendError::PreexistingWritableFd { .. } => "preexisting_writable_fd",
        BackendError::UnsupportedEnvironment(_) => "unsupported_environment",
    };
    RemoteError {
        code: code.into(),
        message: error.to_string(),
    }
}

#[cfg(target_os = "linux")]
fn peer_is_authorized(
    stream: &UnixStream,
    allowed_gid: Option<u32>,
    trusted_uid: Option<u32>,
) -> Result<bool, ProtocolError> {
    use std::mem::{size_of, zeroed};
    use std::os::fd::AsRawFd;

    // SAFETY: `ucred` is a plain C struct initialized before the kernel writes
    // exactly `size_of::<ucred>()` bytes through getsockopt.
    let mut credentials: libc::ucred = unsafe { zeroed() };
    let mut length = size_of::<libc::ucred>() as libc::socklen_t;
    // SAFETY: the socket FD is valid for this call and both pointers reference
    // writable storage whose size is provided in `length`.
    let result = unsafe {
        libc::getsockopt(
            stream.as_raw_fd(),
            libc::SOL_SOCKET,
            libc::SO_PEERCRED,
            (&mut credentials as *mut libc::ucred).cast(),
            &mut length,
        )
    };
    if result != 0 {
        return Err(std::io::Error::last_os_error().into());
    }
    // SAFETY: `geteuid` has no preconditions and does not dereference pointers.
    if let Some(uid) = trusted_uid {
        return Ok(credentials.uid == uid);
    }
    let service_uid = unsafe { libc::geteuid() };
    Ok(credentials.uid == 0
        || credentials.uid == service_uid
        || allowed_gid.is_some_and(|gid| credentials.gid == gid))
}

#[cfg(not(target_os = "linux"))]
fn peer_is_authorized(
    _stream: &UnixStream,
    _allowed_gid: Option<u32>,
    trusted_uid: Option<u32>,
) -> Result<bool, ProtocolError> {
    Ok(trusted_uid.is_none())
}

#[cfg(test)]
mod tests {
    use std::sync::atomic::{AtomicBool, Ordering};
    use std::sync::mpsc;

    use agentsight_enforcement_protocol::{
        ApplyCredentialPolicy, ApplyPolicy, Binding, CredentialExfiltrationPolicy,
        DestinationScope, FILE_PROTECTION_POLICY_VERSION, FileProtectionPolicy,
        FileProtectionTarget, FileProtectionTargetKind, FileProtectionTopologyMode,
        FileProtections, HealthStatus, PolicyMode, ReplacePolicy, ReplacementPolicy,
        ReplacementSource, SecurityEvent, ViolationEvent,
    };

    use super::*;
    use crate::MockBackend;

    #[test]
    fn remote_error_code_names_preexisting_writable_map() {
        let error = remote_backend_error(BackendError::PreexistingWritableMap {
            pid: 7,
            path: "/protected/keep.txt".into(),
        });
        assert_eq!(error.code, "preexisting_writable_map");
        let error = remote_backend_error(BackendError::PreexistingWritableFd {
            pid: 7,
            path: "/protected/keep.txt".into(),
        });
        assert_eq!(error.code, "preexisting_writable_fd");
    }

    #[test]
    fn peer_driven_accept_errors_are_transient() {
        for errno in [
            libc::EMFILE,
            libc::ENFILE,
            libc::ENOMEM,
            libc::ENOBUFS,
            libc::ECONNABORTED,
            libc::EINTR,
        ] {
            assert!(
                is_transient_accept_error(&std::io::Error::from_raw_os_error(errno)),
                "errno {errno} must be retried"
            );
        }
        assert!(!is_transient_accept_error(
            &std::io::Error::from_raw_os_error(libc::EACCES)
        ));
        assert!(!is_transient_accept_error(&std::io::Error::other(
            "synthetic error carries no errno"
        )));
    }

    struct ServiceTestBackend {
        pid_commands: bool,
        active: Arc<AtomicBool>,
    }

    fn credential_policy() -> ApplyCredentialPolicy {
        ApplyCredentialPolicy {
            binding_id: Uuid::new_v4(),
            agent_id: "fixture-agent".into(),
            session_id: None,
            root_pid: 42,
            process_start_time: 99,
            policy: CredentialExfiltrationPolicy {
                policy_id: "credential-exfiltration".into(),
                revision: 1,
                source_patterns: vec!["/tmp/fixture-credential".into()],
                trusted_endpoints: Vec::new(),
                taint_label: "CREDENTIAL".into(),
                taint_ttl_secs: 900,
                destination_scope: DestinationScope::PublicIpv4,
                mode: PolicyMode::Audit,
            },
        }
    }

    fn replacement_policy() -> ReplacePolicy {
        let source = ApplyPolicy {
            binding_id: Uuid::new_v4(),
            agent_id: "fixture-agent".into(),
            session_id: None,
            root_pid: 42,
            process_start_time: 99,
            policy_id: "fixture-audit".into(),
            policy_revision: "1".into(),
            policy_dsl: "label AGENT".into(),
            policy_mode: Some(PolicyMode::Audit),
            file_protection_policy: None,
        };
        let mut target = source.clone();
        target.binding_id = Uuid::new_v4();
        target.policy_id = "fixture-enforce".into();
        ReplacePolicy {
            expected: Binding {
                request: source,
                state: agentsight_enforcement_protocol::BindingState::Enforced,
                message: None,
                domain_id: Some(1),
            },
            source: ReplacementSource::Generic,
            replacement: ReplacementPolicy::Generic(target),
        }
    }

    #[test]
    fn controlled_service_shutdown_detaches_active_bindings() {
        let backend = Arc::new(MockBackend::new());
        let request = replacement_policy().expected.request;
        backend
            .apply(request)
            .expect("fixture binding should become active");
        let socket_path = std::env::temp_dir().join(format!(
            "as-shutdown-{}.sock",
            &Uuid::new_v4().to_string()[..8]
        ));
        let service = EnforcerService::bind(&socket_path, Arc::clone(&backend), None)
            .expect("fixture service should bind");
        let stop = AtomicBool::new(true);

        service
            .serve_until(&stop)
            .expect("controlled shutdown should clean the backend");

        assert!(
            EnforcementBackend::bindings(backend.as_ref())
                .expect("bindings should remain queryable")
                .is_empty()
        );
        let _ = std::fs::remove_file(socket_path);
    }

    #[test]
    fn cgroup_only_worker_rejects_pid_requests_before_subscription_ack() {
        use agentsight_enforcement_protocol::{CgroupOperation, CgroupRequest, CgroupResponse};

        let backend = Arc::new(ServiceTestBackend {
            pid_commands: false,
            active: Arc::new(AtomicBool::new(false)),
        });
        let subscriptions = Arc::new(RequiredSubscriptions::default());
        let exchange = |command| {
            let (service, mut client) = UnixStream::pair().unwrap();
            let request = Request::new(command);
            write_frame(&mut client, &request).unwrap();
            client.shutdown(std::net::Shutdown::Write).unwrap();
            handle_connection(service, backend.clone(), subscriptions.clone(), None, None).unwrap();
            let response = read_frame::<_, Response>(&mut BufReader::new(client))
                .unwrap()
                .unwrap();
            assert_eq!(response.request_id, request.request_id);
            response.result
        };
        for command in [
            Command::Health,
            Command::SubscribeRequiredViolations {
                subscription_id: Uuid::new_v4(),
            },
            Command::SubscribeSecurityEvents,
        ] {
            assert_eq!(
                exchange(command).unwrap_err().code,
                "unsupported_environment"
            );
        }
        let capabilities = exchange(Command::Cgroup(CgroupRequest {
            operation: CgroupOperation::GetCapabilities,
        }));
        assert!(matches!(
            capabilities,
            Ok(ResponseBody::Cgroup(CgroupResponse::Capabilities(_)))
        ));
    }

    impl EnforcementBackend for ServiceTestBackend {
        fn supports_pid_commands(&self) -> bool {
            self.pid_commands
        }

        fn health(&self) -> Result<HealthStatus, BackendError> {
            Ok(HealthStatus {
                ready: true,
                backend: "detach-race".into(),
                capabilities:
                    agentsight_enforcement_protocol::EnforcementCapabilities::mock_development(),
                message: None,
            })
        }

        fn apply(&self, _request: ApplyPolicy) -> Result<Binding, BackendError> {
            Err(BackendError::KernelFailure(
                "fixture apply is driven by the test interleaving".into(),
            ))
        }

        fn apply_credential_policy(
            &self,
            _request: ApplyCredentialPolicy,
        ) -> Result<Binding, BackendError> {
            Err(BackendError::KernelFailure(
                "fixture does not apply credential policies".into(),
            ))
        }

        fn replace(&self, _request: ReplacePolicy) -> Result<ReplaceOutcome, BackendError> {
            Err(BackendError::KernelFailure(
                "fixture does not replace policies".into(),
            ))
        }

        fn detach(&self, binding_id: Uuid) -> Result<(), BackendError> {
            if self.active.swap(false, Ordering::AcqRel) {
                Ok(())
            } else {
                Err(BackendError::MissingBinding(binding_id))
            }
        }

        fn bindings(&self) -> Result<Vec<Binding>, BackendError> {
            Ok(Vec::new())
        }

        fn subscribe(&self, _id: Uuid, _class: SubscriberClass) -> Receiver<ViolationEvent> {
            mpsc::sync_channel(1).1
        }

        fn unsubscribe(&self, _id: Uuid) {}

        fn record_required_delivery_loss(&self, _count: u64) {}

        fn subscribe_security_events(&self) -> Receiver<SecurityEvent> {
            mpsc::sync_channel(1).1
        }

        fn record_security_delivery_loss(&self, _count: u64) {}
    }

    #[test]
    fn disconnect_during_leased_operation_rolls_back_the_side_effect() {
        let (service_stream, peer_stream) =
            UnixStream::pair().expect("fixture socket pair should open");
        let subscription_id = Uuid::new_v4();
        let subscriptions = Arc::new(RequiredSubscriptions::default());
        subscriptions
            .install(subscription_id, &service_stream)
            .expect("fixture subscription should install");
        let (operation_entered, entered) = mpsc::channel();
        let (release_operation, released) = mpsc::channel();
        let rolled_back = Arc::new(AtomicBool::new(false));
        let thread_subscriptions = Arc::clone(&subscriptions);
        let thread_rolled_back = Arc::clone(&rolled_back);

        let operation = thread::spawn(move || {
            thread_subscriptions.with_current(
                subscription_id,
                || {
                    operation_entered
                        .send(())
                        .expect("fixture receiver should remain");
                    released.recv().expect("operation should be released");
                    Ok(())
                },
                |_| {
                    thread_rolled_back.store(true, Ordering::Release);
                    Ok(())
                },
            )
        });
        entered.recv().expect("operation should enter");
        drop(peer_stream);
        release_operation
            .send(())
            .expect("operation should still be running");

        let result = operation.join().expect("operation should stop");
        assert!(matches!(
            result,
            Err(error) if error.code == REQUIRED_SUBSCRIPTION_UNAVAILABLE
        ));
        assert!(rolled_back.load(Ordering::Acquire));
    }

    #[test]
    fn concurrent_detach_is_serialized_after_a_rejected_leased_apply() {
        let (service_stream, peer_stream) =
            UnixStream::pair().expect("fixture socket pair should open");
        let subscription_id = Uuid::new_v4();
        let binding_id = Uuid::new_v4();
        let subscriptions = Arc::new(RequiredSubscriptions::default());
        subscriptions
            .install(subscription_id, &service_stream)
            .expect("fixture subscription should install");
        let active = Arc::new(AtomicBool::new(true));
        let backend = Arc::new(ServiceTestBackend {
            pid_commands: true,
            active: Arc::clone(&active),
        });
        let (apply_entered, entered) = mpsc::channel();
        let (release_apply, released) = mpsc::channel();
        let apply_subscriptions = Arc::clone(&subscriptions);
        let apply_active = Arc::clone(&active);
        let apply = thread::spawn(move || {
            apply_subscriptions.with_current(
                subscription_id,
                || {
                    apply_entered
                        .send(())
                        .expect("fixture receiver should remain");
                    released.recv().expect("apply should be released");
                    apply_active.store(true, Ordering::Release);
                    Ok(((), false))
                },
                |(_, created)| {
                    if *created {
                        apply_active.store(false, Ordering::Release);
                    }
                    Ok(())
                },
            )
        });
        entered.recv().expect("apply should enter");

        let detach_backend = Arc::clone(&backend);
        let detach_subscriptions = Arc::clone(&subscriptions);
        let (detach_started, started) = mpsc::channel();
        let (detach_completed, detached) = mpsc::channel();
        let detach = thread::spawn(move || {
            detach_started
                .send(())
                .expect("fixture receiver should remain");
            let result = dispatch(
                &*detach_backend,
                &detach_subscriptions,
                Command::DetachAgent { binding_id },
            );
            detach_completed
                .send(())
                .expect("fixture receiver should remain");
            result
        });
        started.recv().expect("detach should start");
        let detached_before_apply_finished =
            detached.recv_timeout(Duration::from_millis(100)).is_ok();
        drop(peer_stream);
        release_apply
            .send(())
            .expect("apply should still be running");

        let apply_result = apply.join().expect("apply should stop");
        let detach_result = detach.join().expect("detach should stop");
        assert!(!detached_before_apply_finished);
        assert!(matches!(
            apply_result,
            Err(error) if error.code == REQUIRED_SUBSCRIPTION_UNAVAILABLE
        ));
        assert_eq!(detach_result, Ok(ResponseBody::Detached));
        assert!(!active.load(Ordering::Acquire));
    }

    #[test]
    fn leased_structured_apply_returns_compile_failure_without_a_binding() {
        let backend = crate::MockBackend::new();
        let subscriptions = RequiredSubscriptions::default();
        let subscription_id = Uuid::new_v4();
        let (service_stream, _peer_stream) =
            UnixStream::pair().expect("fixture socket pair should open");
        subscriptions
            .install(subscription_id, &service_stream)
            .expect("required subscription should install");
        let mut request = replacement_policy().expected.request;
        request.policy_dsl.clear();
        request.file_protection_policy = Some(FileProtectionPolicy {
            version: FILE_PROTECTION_POLICY_VERSION,
            topology_mode: FileProtectionTopologyMode::StaticAtApply,
            targets: vec![FileProtectionTarget {
                path: "/fixture/protected".into(),
                kind: FileProtectionTargetKind::ExactFile,
                protections: FileProtections {
                    delete: true,
                    ordinary_write: false,
                    read: false,
                },
                exclusions: Vec::new(),
            }],
        });

        let result = dispatch(
            &backend,
            &subscriptions,
            Command::ApplyPolicyLeased {
                request,
                required_subscription_id: subscription_id,
            },
        );

        assert!(matches!(
            result,
            Err(error)
                if error.code == "compile_failure"
                    && error.message.contains("structured file protection policies")
        ));
        assert!(
            backend
                .bindings()
                .expect("bindings should remain queryable")
                .is_empty()
        );
    }

    #[test]
    fn unleased_credential_apply_is_rejected() {
        let backend = crate::MockBackend::new();
        let subscriptions = RequiredSubscriptions::default();

        let result = dispatch(
            &backend,
            &subscriptions,
            Command::ApplyCredentialPolicy(credential_policy()),
        );

        assert!(matches!(
            result,
            Err(error) if error.code == "required_subscription_unavailable"
        ));
    }

    #[test]
    fn unleased_replacement_is_rejected() {
        let backend = crate::MockBackend::new();
        let subscriptions = RequiredSubscriptions::default();

        let result = dispatch(
            &backend,
            &subscriptions,
            Command::ReplacePolicy(replacement_policy()),
        );

        assert!(matches!(
            result,
            Err(error) if error.code == REQUIRED_SUBSCRIPTION_UNAVAILABLE
        ));
    }

    #[test]
    fn replacement_rollback_accepts_a_restored_live_process_identity() {
        let backend = crate::MockBackend::new();
        let source_request = replacement_policy().expected.request;
        let source = backend
            .apply(source_request.clone())
            .expect("source policy should apply");
        let mut target_request = source_request;
        target_request.binding_id = Uuid::new_v4();
        target_request.policy_id = "fixture-enforce".into();
        target_request.root_pid = 77;
        target_request.process_start_time = 123;
        let replacement = ReplacePolicy {
            expected: source,
            source: ReplacementSource::Generic,
            replacement: ReplacementPolicy::Generic(target_request),
        };
        let outcome = backend
            .replace(replacement.clone())
            .expect("replacement should apply");

        rollback_replacement(&backend, &replacement, &outcome)
            .expect("rollback should accept the restored live process identity");

        let restored = backend
            .bindings()
            .expect("bindings should load")
            .into_iter()
            .find(|binding| binding.request.binding_id == replacement.expected.request.binding_id)
            .expect("source policy should be restored");
        assert_eq!(restored.request.root_pid, 77);
        assert_eq!(restored.request.process_start_time, 123);
    }

    #[test]
    fn security_subscription_counts_events_lost_behind_a_failed_ack() {
        let backend = Arc::new(MockBackend::new());
        let request = credential_policy();
        let binding = backend
            .apply_credential_policy(request)
            .expect("fixture credential policy should apply");
        // Emit the normalized chain while no subscriber is connected: the hub
        // records four lost events and queues one recovery frame for the next
        // subscriber.
        backend
            .emit_credential_exfiltration(
                binding.request.binding_id,
                "/tmp/fixture-credential",
                "8.8.8.8",
            )
            .expect("fixture chain should emit");

        let (service_stream, client_stream) =
            UnixStream::pair().expect("fixture socket pair should open");
        write_frame(
            &mut &client_stream,
            &Request::new(Command::SubscribeSecurityEvents),
        )
        .expect("fixture request should encode");
        drop(client_stream);

        let subscriptions = Arc::new(RequiredSubscriptions::default());
        let result = handle_connection(
            service_stream,
            Arc::clone(&backend),
            subscriptions,
            None,
            None,
        );

        // A peer that disappears before its acknowledgement can be written is
        // a normal subscription termination, and the queued recovery frame it
        // never received must still count as delivery loss.
        assert!(result.is_ok());
        let health = backend.health().expect("mock health should load");
        assert!(!health.ready);
        assert_eq!(
            health.message.as_deref(),
            Some(
                "mock backend does not enforce kernel operations; security event delivery loss: dropped_events=5"
            )
        );
    }

    #[test]
    fn remote_backend_error_maps_unsupported_environment_code() {
        let remote = remote_backend_error(BackendError::UnsupportedEnvironment(
            "pid-ns container".into(),
        ));
        assert_eq!(remote.code, "unsupported_environment");
        assert!(remote.message.contains("pid-ns container"));
    }

    #[test]
    fn mixed_class_subscription_reuse_preserves_observer_when_next_required_replaces_stale_previous()
     {
        let backend = MockBackend::new();
        let apply = replacement_policy().expected.request;
        backend
            .apply(apply.clone())
            .expect("fixture policy should apply");
        let subscriptions = RequiredSubscriptions::default();
        let (stream_a, _peer_a) = UnixStream::pair().expect("fixture socket pair should open");
        let (stream_b, _peer_b) = UnixStream::pair().expect("fixture socket pair should open");
        let (stream_c, _peer_c) = UnixStream::pair().expect("fixture socket pair should open");

        let shared_id = Uuid::new_v4();
        let next_required_id = Uuid::new_v4();

        // Required A registers `shared_id`, then BestEffort B reuses `shared_id`
        // (advancing `generations[shared_id]` while `current` still holds A's
        // stale entry until A's thread finishes), and Required C registers
        // `next_required_id` before A runs `finish`.
        let (gen_a, _rx_a) = subscriptions
            .begin(&backend, shared_id, SubscriberClass::Required, &stream_a)
            .expect("required A should begin");
        let (_gen_b, rx_b) = subscriptions
            .begin(&backend, shared_id, SubscriberClass::BestEffort, &stream_b)
            .expect("best-effort B should begin");
        let (gen_c, rx_c) = subscriptions
            .begin(
                &backend,
                next_required_id,
                SubscriberClass::Required,
                &stream_c,
            )
            .expect("required C should begin");
        subscriptions.finish(&backend, shared_id, gen_a, SubscriberClass::Required);

        assert!(subscriptions.is_current(next_required_id, gen_c));
        let violation = ViolationEvent {
            event_id: Uuid::new_v4(),
            binding_id: apply.binding_id,
            agent_id: apply.agent_id,
            session_id: apply.session_id,
            policy_id: apply.policy_id,
            policy_revision: apply.policy_revision,
            pid: apply.root_pid,
            ppid: Some(1),
            process_start_time: apply.process_start_time,
            operation: "open".into(),
            target: "/tmp/secret".into(),
            effect: agentsight_enforcement_protocol::Effect::Block,
            blocked: true,
            killed: false,
            rule_id: Some("block-secret".into()),
            reason: Some("fixture mixed-class subscription reuse".into()),
            occurred_at_ns: 100,
            observed_at_ns: 101,
            actplane_revision: "mock".into(),
        };
        backend
            .publish_violation(violation.clone())
            .expect("violation should publish");
        assert_eq!(rx_c.try_recv(), Ok(violation.clone()));
        assert_eq!(
            rx_b.try_recv(),
            Ok(violation),
            "evicting stale required A must not unsubscribe active best-effort B on the same id"
        );
    }
}
