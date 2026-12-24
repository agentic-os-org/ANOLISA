//! Remember the service selected by a mutable configuration path, without storing policy.

use super::{run::CANCELLED, Result};
use aw_service::{
    launch_service::{self, EnsuredService},
    Client, Identity,
};
use serde::{Deserialize, Serialize};
use sha2::{Digest, Sha256};
use std::{
    fs::{self, DirBuilder, File, OpenOptions},
    io::{ErrorKind, Read, Write},
    os::{
        fd::AsRawFd,
        unix::{
            ffi::OsStrExt,
            fs::{DirBuilderExt, MetadataExt, OpenOptionsExt},
        },
    },
    path::{Path, PathBuf},
    sync::atomic::Ordering,
    time::{Duration, Instant},
};

#[derive(Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
struct Connection {
    configuration: PathBuf,
    socket: PathBuf,
    identity: Identity,
}

impl Connection {
    fn matches(&self, paths: &launch_service::ServicePaths) -> bool {
        self.socket == paths.socket && self.identity.config_revision == paths.config_revision
    }
}

fn private_directory(path: &Path, create: bool) -> Result<bool> {
    if create {
        match DirBuilder::new().mode(0o700).create(path) {
            Ok(()) => {}
            Err(error) if error.kind() == ErrorKind::AlreadyExists => {}
            Err(error) => return Err(error.into()),
        }
    }
    let metadata = match fs::symlink_metadata(path) {
        Ok(metadata) => metadata,
        Err(error) if error.kind() == ErrorKind::NotFound => return Ok(false),
        Err(error) => return Err(error.into()),
    };
    if !metadata.is_dir()
        || metadata.uid() != unsafe { libc::geteuid() }
        || metadata.mode() & 0o7777 != 0o700
    {
        return Err("unsafe AW connection directory".into());
    }
    Ok(true)
}

fn location(config: &Path, create: bool) -> Result<Option<(PathBuf, PathBuf)>> {
    let configuration = config.canonicalize()?;
    let runtime = std::env::var_os("XDG_RUNTIME_DIR")
        .filter(|value| !value.is_empty())
        .map(PathBuf::from);
    let root = match &runtime {
        Some(directory) => directory.join("aw"),
        None => PathBuf::from(format!("/tmp/aw-{}", unsafe { libc::geteuid() })),
    };
    let directory = root.join("connections");
    let key = format!("{:x}", Sha256::digest(configuration.as_os_str().as_bytes()));
    let path = directory.join(format!("{key}.json"));
    // Legacy explicit service paths do not use XDG_RUNTIME_DIR. Only impose
    // connection-directory requirements when a record is created or present.
    if !create {
        match fs::symlink_metadata(&path) {
            Ok(_) => {}
            Err(error)
                if matches!(error.kind(), ErrorKind::NotFound | ErrorKind::NotADirectory) =>
            {
                return Ok(None);
            }
            Err(error) => return Err(error.into()),
        }
    }
    if let Some(runtime) = &runtime {
        if !runtime.is_absolute() || !private_directory(runtime, false)? {
            return Err("invalid XDG_RUNTIME_DIR for AW connections".into());
        }
    }
    if !private_directory(&root, create)? {
        return Ok(None);
    }
    if !private_directory(&directory, create)? {
        return Ok(None);
    }
    Ok(Some((configuration, path)))
}

fn private_file(file: &File) -> Result<()> {
    let metadata = file.metadata()?;
    if !metadata.is_file()
        || metadata.uid() != unsafe { libc::geteuid() }
        || metadata.mode() & 0o7777 != 0o600
        || metadata.nlink() != 1
    {
        return Err("unsafe AW connection file".into());
    }
    Ok(())
}

fn read(path: &Path, configuration: &Path) -> Result<Option<Connection>> {
    let file = match OpenOptions::new()
        .read(true)
        .custom_flags(libc::O_NOFOLLOW | libc::O_NONBLOCK)
        .open(path)
    {
        Ok(file) => file,
        Err(error) if error.kind() == ErrorKind::NotFound => return Ok(None),
        Err(error) => return Err(error.into()),
    };
    private_file(&file)?;
    let mut bytes = Vec::new();
    file.take(65537).read_to_end(&mut bytes)?;
    if bytes.len() > 65536 {
        return Err("AW connection file exceeds limit".into());
    }
    let connection: Connection = serde_json::from_slice(&bytes)?;
    if connection.configuration != configuration {
        return Err("AW connection configuration path mismatch".into());
    }
    Ok(Some(connection))
}

fn check_cancelled() -> Result<()> {
    if CANCELLED.load(Ordering::Acquire) {
        return Err("AW connection cancelled".into());
    }
    Ok(())
}

fn lock(path: &Path, deadline: Instant, create: bool) -> Result<File> {
    let file = OpenOptions::new()
        .read(true)
        .write(create)
        .create(create)
        .truncate(false)
        .mode(0o600)
        .custom_flags(libc::O_NOFOLLOW | libc::O_NONBLOCK)
        .open(path.with_extension("lock"))?;
    private_file(&file)?;
    while Instant::now() < deadline {
        check_cancelled()?;
        if unsafe { libc::flock(file.as_raw_fd(), libc::LOCK_EX | libc::LOCK_NB) } == 0 {
            return Ok(file);
        }
        let error = std::io::Error::last_os_error();
        if !matches!(error.kind(), ErrorKind::WouldBlock | ErrorKind::Interrupted) {
            return Err(error.into());
        }
        std::thread::sleep(
            Duration::from_millis(5).min(deadline.saturating_duration_since(Instant::now())),
        );
    }
    Err("AW connection is being changed; retry explicitly".into())
}

// Keep a mutable configuration pinned during a read-only service probe.
// Only a launch that can publish a new record may redirect the configuration.
pub(super) fn lock_recorded(
    config: &Path,
    expected: &launch_service::ServicePaths,
    deadline: Instant,
) -> Result<Option<File>> {
    let Some((configuration, path)) = location(config, false)? else {
        return Ok(None);
    };
    let guard = lock(&path, deadline, false)?;
    if read(&path, &configuration)?.is_some_and(|record| !record.matches(expected)) {
        return Err("configuration path already selects another service".into());
    }
    Ok(Some(guard))
}

pub(super) fn connect_recorded(
    config: &Path,
    expected: Option<&launch_service::ServicePaths>,
    deadline: Instant,
) -> Result<Option<Client>> {
    let Some((configuration, path)) = location(config, false)? else {
        return Ok(None);
    };
    let Some(connection) = read(&path, &configuration)? else {
        return Ok(None);
    };
    if expected.is_some_and(|paths| !connection.matches(paths)) {
        return Err("--binding does not match the recorded AW service".into());
    }
    let client = Client::connect(&connection.socket, deadline)?;
    if client.identity() != &connection.identity {
        return Err("recorded AW service changed; reconnect explicitly before updating".into());
    }
    Ok(Some(client))
}

// Hold the configuration lock across discovery, startup and publication. During
// recovery the recorded socket briefly disappears even though its owner is starting.
struct LockedRecord {
    // A direct restart or a detached child can outlive the original launcher.
    _previous_service: Option<aw_exec::PackageLock>,
    _lock: File,
    path: PathBuf,
    configuration: PathBuf,
    previous: Option<Connection>,
}

impl LockedRecord {
    fn open(config: &Path, create: bool, deadline: Instant) -> Result<Option<Self>> {
        let Some((configuration, path)) = location(config, create)? else {
            return Ok(None);
        };
        let lock = lock(&path, deadline, true)?;
        check_cancelled()?;
        let previous = read(&path, &configuration)?;
        Ok(Some(Self {
            _previous_service: None,
            _lock: lock,
            path,
            configuration,
            previous,
        }))
    }

    fn reconnect(&mut self, bytes: &[u8], deadline: Instant) -> Result<Option<(Client, PathBuf)>> {
        let Some(previous) = &self.previous else {
            return Ok(None);
        };
        let error = match Client::connect(&previous.socket, deadline) {
            Ok(client) => return Ok(Some((client, previous.socket.clone()))),
            Err(aw_service::Error::Io(error))
                if matches!(
                    error.kind(),
                    ErrorKind::NotFound | ErrorKind::ConnectionRefused
                ) =>
            {
                error
            }
            Err(error) => return Err(error.into()),
        };
        let runtime = std::env::var_os("XDG_RUNTIME_DIR").filter(|path| !path.is_empty());
        let paths = launch_service::resolve(bytes, runtime.as_deref().map(Path::new))?;
        let redirected = paths.socket != previous.socket;
        if error.kind() == ErrorKind::NotFound {
            if redirected {
                self._previous_service = launch_service::lock_stopped_service(&previous.socket)?;
            }
        } else if redirected || paths.config_revision != previous.identity.config_revision {
            return Err(error.into());
        }
        Ok(None)
    }

    fn save(self, socket: &Path, client: &Client) -> Result<()> {
        if let Some(previous) = self.previous {
            if previous.socket == socket && &previous.identity == client.identity() {
                return Ok(());
            }
            if previous.socket != socket && previous.socket.try_exists()? {
                return Err("configuration path already selects another service; stop it before reconnecting, or use a separate config path".into());
            }
        }
        let connection = Connection {
            configuration: self.configuration,
            socket: socket.into(),
            identity: client.identity().clone(),
        };
        let directory = self.path.parent().ok_or("connection path has no parent")?;
        let mut temporary = tempfile::NamedTempFile::new_in(directory)?;
        temporary.write_all(&serde_json::to_vec(&connection)?)?;
        temporary.as_file().sync_all()?;
        temporary.persist(&self.path)?;
        File::open(directory)?.sync_all()?;
        Ok(())
    }
}

// Managed launches always require the configured endpoint and its audit checks.
pub(super) fn launch(
    config: &Path,
    bytes: &[u8],
    executable: &Path,
    create: bool,
    deadline: Instant,
) -> Result<EnsuredService> {
    let record = launch_record(config, bytes, create, deadline)?;
    let service =
        launch_service::ensure_service_cancellable(bytes, executable, deadline, &CANCELLED)?;
    if let Some(record) = record {
        record.save(&service.paths.socket, &service.client)?;
    }
    Ok(service)
}

fn launch_record(
    config: &Path,
    bytes: &[u8],
    create: bool,
    deadline: Instant,
) -> Result<Option<LockedRecord>> {
    let Some(mut record) = LockedRecord::open(config, create, deadline)? else {
        return Ok(None);
    };
    let probe = deadline.min(Instant::now() + Duration::from_secs(5));
    if let Some((client, _)) = record.reconnect(bytes, probe)? {
        if client.identity().config_revision != launch_service::config_revision(bytes) {
            return Err("configuration path already selects another service; use aw update for its active instances or stop it before launching the edited configuration".into());
        }
    }
    Ok(Some(record))
}

// Release the record before the helper repeats discovery under the startup
// lock. Only a missing or refused on-demand endpoint can need that helper.
pub(super) fn reuse_service(
    config: &Path,
    bytes: &[u8],
    paths: &launch_service::ServicePaths,
    deadline: Instant,
) -> Result<Option<u32>> {
    let record = launch_record(config, bytes, false, deadline)?;
    let (client, pid) = match launch_service::probe_service(paths, deadline) {
        Ok(service) => service,
        Err(aw_service::Error::Io(error))
            if paths.on_demand()
                && matches!(
                    error.kind(),
                    ErrorKind::NotFound | ErrorKind::ConnectionRefused
                ) =>
        {
            return Ok(None)
        }
        Err(error) => return Err(error.into()),
    };
    if let Some(record) = record {
        record.save(&paths.socket, &client)?;
    }
    Ok(Some(pid))
}

// Keep an owned child handle alive until the caller finishes using the client.
pub(super) enum ConnectedService {
    Recorded(Client, PathBuf),
    Ensured(EnsuredService),
}

impl ConnectedService {
    pub(super) fn parts(&self) -> (&Client, &Path) {
        match self {
            Self::Recorded(client, socket) => (client, socket),
            Self::Ensured(service) => (&service.client, &service.paths.socket),
        }
    }
}

// Attachments may apply an edited policy to the live service. Each entrypoint
// checks its own admission requirements before accepting a new generation.
pub(super) fn connect_or_start(
    config: &Path,
    bytes: &[u8],
    deadline: Instant,
    start: impl FnOnce() -> Result<EnsuredService>,
    check: impl FnOnce(&Client) -> Result<()>,
) -> Result<ConnectedService> {
    let mut record =
        LockedRecord::open(config, true, deadline)?.ok_or("AW connection directory missing")?;
    let existing = record.reconnect(bytes, deadline)?;
    check_cancelled()?;
    let selected = match existing {
        Some((client, socket)) => ConnectedService::Recorded(client, socket),
        None => ConnectedService::Ensured(start()?),
    };
    let (client, socket) = selected.parts();
    check(client)?;
    record.save(socket, client)?;
    Ok(selected)
}

pub(crate) fn forget(config: &Path, identity: &Identity) -> Result<()> {
    let deadline = Instant::now() + Duration::from_secs(1);
    let Some(record) = LockedRecord::open(config, false, deadline)? else {
        return Ok(());
    };
    if record
        .previous
        .is_some_and(|previous| &previous.identity == identity)
    {
        fs::remove_file(record.path)?;
    }
    Ok(())
}
