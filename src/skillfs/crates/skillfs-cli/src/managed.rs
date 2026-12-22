//! Managed mount supervisor for SkillFS.
//!
//! `skillfs mount --managed <SOURCE> <MOUNTPOINT>` keeps the mount desired
//! state as "mounted" until an explicit `skillfs stop <MOUNTPOINT>` clears
//! it. This survives the caller's process group being torn down (for
//! example when the OpenClaw gateway that launched SkillFS restarts).
//!
//! Three roles share the `skillfs` binary:
//!
//! * **client** — `skillfs mount --managed ...`: writes managed state,
//!   spawns a detached supervisor in its own session (`setsid`), waits for
//!   the mount to become ready, then returns.
//! * **supervisor** — `skillfs supervise --instance <id>` (hidden): runs the
//!   foreground FUSE worker and remounts it after a bounded backoff whenever
//!   it exits while the desired state is still "mounted". A `kill -9`ed worker
//!   leaves a dead FUSE endpoint (mounted but `ENOTCONN`); the supervisor
//!   detects and unmounts that stale endpoint before starting a replacement.
//! * **worker** — `skillfs mount --foreground ...`: the ordinary foreground
//!   mount path, unchanged.
//!
//! State lives under `$XDG_RUNTIME_DIR/skillfs/` (or `/run/user/<uid>/skillfs/`,
//! falling back to `/tmp/skillfs-<uid>/`). The instance id is derived from the
//! canonical mountpoint so `mount` and `stop` agree on the same instance.

use std::collections::hash_map::DefaultHasher;
use std::error::Error;
use std::hash::{Hash, Hasher};
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::time::{Duration, Instant};

use serde::{Deserialize, Serialize};
use tracing::{info, warn};

mod backing;
pub(super) mod live;
mod options;
pub(super) use backing::setup as setup_backing;

const FSNAME_ENV: &str = "SKILLFS_MANAGED_FSNAME";

/// Mount source passed to the foreground worker by its managed supervisor.
pub(super) fn worker_fsname() -> Option<String> {
    std::env::var(FSNAME_ENV)
        .ok()
        .filter(|name| !name.is_empty())
}

/// Give a busy backing bind time to drain. The next stop can recover the
/// recorded resources if a holder outlasts the worker.
pub(super) async fn release_worker_backing(
    root: Option<&skillfs_fuse::security::LedgerBackingRoot>,
) {
    let Some(root) = root.filter(|_| worker_fsname().is_some()) else {
        return;
    };
    let deadline = Instant::now() + Duration::from_secs(30);
    while let Err(error) = root.try_cleanup() {
        if error.raw_os_error() != Some(libc::EBUSY) || Instant::now() >= deadline {
            warn!(%error, path = %root.path().display(), "backing cleanup deferred to stop");
            break;
        }
        tokio::time::sleep(Duration::from_secs(1)).await;
    }
}

/// Schema version for the on-disk managed state file.
pub const STATE_SCHEMA_VERSION: u32 = 1;

/// Initial remount backoff after an unexpected worker exit.
const INITIAL_BACKOFF_MS: u64 = 200;
/// Upper bound on the remount backoff.
const MAX_BACKOFF_MS: u64 = 5_000;
/// A worker that ran at least this long is treated as a healthy mount whose
/// later exit is not part of a crash loop, so the backoff resets.
const STABLE_RUN_SECS: u64 = 10;
/// Maximum consecutive sub-`STABLE_RUN_SECS` worker failures before the
/// supervisor gives up remounting. Bounds a crash loop caused by a persistently
/// failing worker (bad config, FUSE unavailable, EBUSY, ...).
const MAX_FAST_FAILURES: u32 = 5;
/// Poll interval while waiting on the worker child.
const WORKER_POLL_MS: u64 = 200;
/// How long the client waits for the mount to become ready before failing.
///
/// The worker pays the full mount startup cost before the FUSE session
/// serves: the 24-command environment probe (`EnvironmentProfile::detect`
/// spawns one `which` per whitelisted command) plus store discovery and the
/// session start. On a host with slow process spawns (WSL, network home
/// directories) that probe alone was measured at ~10 s, so a 10 s budget
/// tore down a worker that was still probing — the readiness failure
/// surfaced an empty worker log tail, the classic still-starting shape.
/// 30 s keeps the same slow-startup regime inside the budget while the
/// failure path (supervisor died, worker crashed) still reports quickly.
const READY_TIMEOUT_MS: u64 = 30_000;
/// How long `stop` waits for processes to exit / the mount to disappear.
const STOP_TIMEOUT_MS: u64 = 10_000;

/// Desired lifecycle state for a managed mount.
#[derive(Serialize, Deserialize, Clone, Copy, Debug, PartialEq, Eq)]
#[serde(rename_all = "lowercase")]
pub enum DesiredState {
    /// The supervisor should keep the mount alive, remounting on exit.
    Mounted,
    /// An explicit stop cleared the desired state; do not remount.
    Stopped,
}

/// Validated config-mode roots and effective behavior fixed at managed start.
/// Absence in old state retains positional-mode request matching.
#[derive(Serialize, Deserialize, Clone, Debug, PartialEq, Eq)]
pub struct ManagedMountConfig {
    /// Canonical roots, deduplicated in precedence order.
    pub sources: Vec<PathBuf>,
    /// Canonical paths and IDs are frozen for worker restarts.
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub(super) packages: Vec<super::mount_file::PackageConfig>,
    /// Effective permission for users other than the mounter.
    pub allow_other: bool,
    /// Effective read-only setting, including the multi-source requirement.
    pub read_only: bool,
}

/// On-disk record describing a managed mount instance.
#[derive(Serialize, Deserialize, Clone, Debug)]
pub struct ManagedState {
    pub schema_version: u32,
    pub instance_id: String,
    pub mountpoint: String,
    pub source: String,
    /// Config-mode identity; absent for legacy positional managed mounts.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub mount_config: Option<ManagedMountConfig>,
    /// Kernel mount source identifying this instance across worker restarts.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub fsname: Option<String>,
    pub worker_program: String,
    /// Executable identity captured before launching the supervisor and worker.
    /// Absent in legacy state, which verifies the current `worker_program` file.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub worker_identity: Option<ExecutableIdentity>,
    pub worker_args: Vec<String>,
    pub desired_state: DesiredState,
}

/// Filesystem identity of an executable, stable across links and unlinking.
#[derive(Serialize, Deserialize, Clone, Copy, Debug, PartialEq, Eq)]
pub struct ExecutableIdentity {
    device: u64,
    inode: u64,
}

impl ExecutableIdentity {
    fn read(path: impl AsRef<Path>) -> std::io::Result<Self> {
        use std::os::unix::fs::MetadataExt;

        let metadata = std::fs::metadata(path)?;
        Ok(Self {
            device: metadata.dev(),
            inode: metadata.ino(),
        })
    }
}

/// Sequence that makes every staging path unique inside this process.
static STATE_STAGING_SEQUENCE: AtomicU64 = AtomicU64::new(0);

/// How many staging names one save may try before giving up. A name can only
/// be taken by an entry stranded by a crashed save under the same pid.
const MAX_STAGING_ATTEMPTS: usize = 16;

/// Create the exclusive staging file for one state save, next to `path`.
///
/// The name carries the target's file name plus the pid (separating
/// processes) and a fresh sequence number from `counter` (separating saves
/// inside one process, threads included), so no two saves ever share a path
/// and no call can unlink, write through, or publish another call's staging
/// entry. `create_new` refuses to write through an entry already sitting at
/// a candidate name — a planted symlink included — and the next name is used
/// instead; only the writer that created a staging file may remove it.
///
/// `counter` is a parameter (and production passes the process-global
/// [`STATE_STAGING_SEQUENCE`]) so the security tests can inject a private
/// counter and know the exact candidate names their save will try,
/// independently of what other tests running in parallel do to the global
/// one — a pre-planted entry is then guaranteed to be hit, not merely
/// likely.
fn create_staging_file(
    path: &Path,
    counter: &AtomicU64,
) -> std::io::Result<(PathBuf, std::fs::File)> {
    use std::os::unix::fs::OpenOptionsExt;
    let dir = path.parent().ok_or_else(|| {
        std::io::Error::new(
            std::io::ErrorKind::Unsupported,
            "state path has no parent directory to stage in",
        )
    })?;
    let file_name = path.file_name().ok_or_else(|| {
        std::io::Error::new(
            std::io::ErrorKind::Unsupported,
            "state path has no file name to stage under",
        )
    })?;
    let prefix = file_name.to_string_lossy();
    for _ in 0..MAX_STAGING_ATTEMPTS {
        let candidate = dir.join(format!(
            ".{prefix}.{}.{}.tmp",
            std::process::id(),
            counter.fetch_add(1, Ordering::Relaxed)
        ));
        match std::fs::OpenOptions::new()
            .write(true)
            .create_new(true)
            // FUSE workers clear their umask; managed records belong to the mounting user.
            .mode(0o600)
            .open(&candidate)
        {
            Ok(file) => return Ok((candidate, file)),
            Err(error) if error.kind() == std::io::ErrorKind::AlreadyExists => continue,
            Err(error) => return Err(error),
        }
    }
    Err(std::io::Error::new(
        std::io::ErrorKind::AlreadyExists,
        "every candidate staging path for the managed state file is taken",
    ))
}

impl ManagedState {
    fn load(path: &Path) -> Result<Self, Box<dyn Error>> {
        let raw = std::fs::read_to_string(path)?;
        let state: ManagedState = serde_json::from_str(&raw)?;
        Ok(state)
    }

    fn save(&self, path: &Path) -> Result<(), Box<dyn Error>> {
        self.save_with_counter(path, &STATE_STAGING_SEQUENCE)
    }

    /// [`Self::save`] with the staging-sequence source injected. Production
    /// always saves through [`Self::save`] and the process-global counter;
    /// tests pass a private counter so the candidate names their save will
    /// try are fully deterministic under default parallel `cargo test`.
    fn save_with_counter(&self, path: &Path, counter: &AtomicU64) -> Result<(), Box<dyn Error>> {
        let raw = serde_json::to_string_pretty(self)?;
        write_staged(path, &raw, counter)
    }
}

/// Publish a complete state or resolved mount file using exclusive staging.
fn write_staged(path: &Path, raw: &str, counter: &AtomicU64) -> Result<(), Box<dyn Error>> {
    let (tmp, mut file) = create_staging_file(path, counter)?;
    let result = (|| {
        use std::io::Write;
        file.write_all(raw.as_bytes())?;
        std::fs::rename(&tmp, path)
    })();
    if result.is_err() {
        // Remove only the staging entry created by this call.
        let _ = std::fs::remove_file(&tmp);
    }
    result.map_err(Into::into)
}

/// Only the supervisor's frozen mount file can carry package identity aliases.
pub(super) fn is_worker_config(path: &Path, mountpoint: &Path) -> bool {
    let id = instance_id_for(mountpoint);
    std::env::var(live::INSTANCE_ENV).as_deref() == Ok(id.as_str())
        && ManagedPaths::new(&id).mount_config == path
}

fn save_mount_config(
    config: &ManagedMountConfig,
    mountpoint: &Path,
    path: &Path,
) -> Result<(), Box<dyn Error>> {
    let file = super::mount_file::MountFile {
        mountpoint: mountpoint.to_path_buf(),
        packages: config.packages.clone(),
        sources: config.sources.clone(),
    };
    write_staged(path, &toml::to_string(&file)?, &STATE_STAGING_SEQUENCE)
}

/// Filesystem paths for a managed mount instance.
pub struct ManagedPaths {
    pub state: PathBuf,
    pub supervisor_pid: PathBuf,
    pub worker_pid: PathBuf,
    pub supervisor_log: PathBuf,
    pub worker_log: PathBuf,
    /// Owned resolved mount specification replayed by config-mode workers.
    pub mount_config: PathBuf,
}

struct ManagedClaim(std::fs::File);

impl Drop for ManagedClaim {
    fn drop(&mut self) {
        use std::os::fd::AsRawFd;

        // A child may still hold a reference to this open file description.
        // Release the lock now instead of waiting for its last reference.
        // SAFETY: This guard still owns the descriptor and flock retains no pointer.
        if unsafe { libc::flock(self.0.as_raw_fd(), libc::LOCK_UN) } != 0 {
            let error = std::io::Error::last_os_error();
            warn!(%error, "could not unlock managed instance claim");
        }
    }
}

impl ManagedPaths {
    // Every client opens the same inode. Leave the empty lock file in place
    // so concurrent callers cannot acquire locks on two generations of it.
    fn claim(&self) -> Result<ManagedClaim, Box<dyn Error>> {
        use std::os::{fd::AsRawFd, unix::fs::OpenOptionsExt};
        let path = self.state.with_extension("lock");
        let file = std::fs::OpenOptions::new()
            .write(true)
            .create(true)
            .truncate(false)
            .mode(0o600)
            .custom_flags(libc::O_NOFOLLOW | libc::O_NONBLOCK)
            .open(&path)?;
        // SAFETY: flock operates on this open descriptor and retains no pointer.
        if unsafe { libc::flock(file.as_raw_fd(), libc::LOCK_EX | libc::LOCK_NB) } != 0 {
            let err = std::io::Error::last_os_error();
            return Err(format!(
                "could not claim managed instance '{}': {err}",
                path.display()
            )
            .into());
        }
        Ok(ManagedClaim(file))
    }

    fn listing(&self) -> PathBuf {
        self.state.with_extension("runtime.json")
    }

    fn new(instance_id: &str) -> Self {
        Self::in_directory(&runtime_dir(), instance_id)
    }

    fn in_directory(dir: &Path, instance_id: &str) -> Self {
        ManagedPaths {
            state: dir.join(format!("{instance_id}.state.json")),
            supervisor_pid: dir.join(format!("{instance_id}.supervisor.pid")),
            worker_pid: dir.join(format!("{instance_id}.worker.pid")),
            supervisor_log: dir.join(format!("{instance_id}.supervisor.log")),
            worker_log: dir.join(format!("{instance_id}.worker.log")),
            mount_config: dir.join(format!("{instance_id}.mount.toml")),
        }
    }
}

/// Resolve the managed-state runtime directory.
///
/// Prefers `$XDG_RUNTIME_DIR/skillfs`, then `/run/user/<uid>/skillfs`, and
/// falls back to `/tmp/skillfs-<uid>` only if neither is usable.
pub fn runtime_dir() -> PathBuf {
    let uid = unsafe { libc::getuid() };
    if let Some(base) = std::env::var_os("XDG_RUNTIME_DIR") {
        let base = PathBuf::from(base);
        if !base.as_os_str().is_empty() {
            return base.join("skillfs");
        }
    }
    let run_user = PathBuf::from(format!("/run/user/{uid}"));
    if run_user.is_dir() {
        return run_user.join("skillfs");
    }
    PathBuf::from(format!("/tmp/skillfs-{uid}"))
}

/// Resolve and secure the managed-state runtime directory.
///
/// The state and pid files under this directory drive process signaling and
/// remount behavior, so the directory must be private to the current user.
/// The directory is created `0700` if missing; if it already exists it must be
/// a real directory (not a symlink) owned by the current uid, and any
/// group/other permission bits are stripped. This matters most for the
/// `/tmp/skillfs-<uid>` fallback, where a hostile actor could pre-create the
/// path.
pub fn secure_runtime_dir() -> Result<PathBuf, Box<dyn Error>> {
    let dir = runtime_dir();
    secure_dir(&dir)?;
    Ok(dir)
}

/// Create `dir` `0700` if missing, or validate + tighten it if it exists.
fn secure_dir(dir: &Path) -> Result<(), Box<dyn Error>> {
    use std::os::unix::fs::{DirBuilderExt, MetadataExt, PermissionsExt};

    let uid = unsafe { libc::getuid() };

    match std::fs::symlink_metadata(dir) {
        Ok(meta) => {
            if meta.file_type().is_symlink() {
                return Err(format!(
                    "refusing to use runtime dir '{}': it is a symlink",
                    dir.display()
                )
                .into());
            }
            if !meta.is_dir() {
                return Err(format!(
                    "runtime path '{}' exists but is not a directory",
                    dir.display()
                )
                .into());
            }
            if meta.uid() != uid {
                return Err(format!(
                    "refusing to use runtime dir '{}': owned by uid {}, expected {}",
                    dir.display(),
                    meta.uid(),
                    uid
                )
                .into());
            }
            // Strip any group/other access bits so pid/state files stay private.
            if meta.mode() & 0o077 != 0 {
                std::fs::set_permissions(dir, std::fs::Permissions::from_mode(0o700)).map_err(
                    |e| format!("failed to tighten runtime dir '{}': {e}", dir.display()),
                )?;
            }
        }
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => {
            std::fs::DirBuilder::new()
                .recursive(true)
                .mode(0o700)
                .create(dir)
                .map_err(|e| format!("failed to create runtime dir '{}': {e}", dir.display()))?;
        }
        Err(e) => {
            return Err(format!("failed to inspect runtime dir '{}': {e}", dir.display()).into());
        }
    }
    Ok(())
}

/// Normalize a mountpoint path for identity purposes: canonicalize if it
/// exists, otherwise fall back to an absolute (lexical) path so `mount` and
/// `stop` derive the same instance id before/after the directory exists.
pub fn normalize_mountpoint(mountpoint: &Path) -> PathBuf {
    if let Ok(canon) = mountpoint.canonicalize() {
        return canon;
    }
    std::path::absolute(mountpoint).unwrap_or_else(|_| mountpoint.to_path_buf())
}

/// Stable, collision-resistant instance id derived from a normalized path.
///
/// Combines a sanitized basename (for human readability) with a hash of the
/// full path (for uniqueness). The id must never start with a dash: it is
/// passed as the value of `--instance` (a leading `-` makes the argument
/// parser read it as an option, so the supervisor dies before writing its
/// pid file) and it prefixes every runtime file name. A dot-prefixed
/// mountpoint — the shape every test harness's tempdir has — sanitizes to a
/// leading dash, so leading dashes are stripped before the readable prefix
/// is cut.
///
/// Only dashes are stripped. Every other id shape the sanitizer can emit —
/// in particular a leading underscore — was already a valid `--instance`
/// value and file-name prefix, so a live supervisor may be sitting on those
/// exact runtime files when the binary is upgraded. Stripping a leading
/// underscore too would silently rename such an instance (`/mnt/_skills`
/// used `_skills-<hash>`): `stop` would miss the incumbent's state and pid
/// files and report success while the old supervisor kept running — free to
/// remount after any later unmount — and a new `mount --managed` would race
/// a competing supervisor for the mountpoint. Preserving every non-dash
/// prefix keeps pre-existing ids byte-identical, and dash-leading ids never
/// worked (the supervisor died in argument parsing, before writing any
/// state), so there is nothing to migrate.
pub fn instance_id_for(normalized: &Path) -> String {
    let mut hasher = DefaultHasher::new();
    normalized.as_os_str().hash(&mut hasher);
    let hash = hasher.finish();

    let base: String = normalized
        .file_name()
        .map(|n| n.to_string_lossy().to_string())
        .unwrap_or_else(|| "root".to_string())
        .chars()
        .map(|c| {
            if c.is_ascii_alphanumeric() || c == '-' || c == '_' {
                c
            } else {
                '-'
            }
        })
        .skip_while(|c| *c == '-')
        .take(24)
        .collect();
    let base = if base.is_empty() {
        "root".to_string()
    } else {
        base
    };
    format!("{base}-{hash:016x}")
}

/// Build the worker argument vector from the client's raw arguments.
///
/// The worker runs the ordinary foreground mount path, so we drop `--managed`
/// and ensure `--foreground` is present. `raw_args` excludes the program name.
pub fn build_worker_args(raw_args: &[String]) -> Vec<String> {
    let mut out: Vec<String> = raw_args
        .iter()
        .filter(|a| a.as_str() != "--managed")
        .cloned()
        .collect();
    if !out.iter().any(|a| a == "--foreground") {
        // Insert right after the `mount` subcommand token so it lands in the
        // subcommand's argument list rather than being read as a global.
        if let Some(pos) = out.iter().position(|a| a == "mount") {
            out.insert(pos + 1, "--foreground".to_string());
        } else {
            out.insert(0, "--foreground".to_string());
        }
    }
    out
}

/// Replay the frozen mount file and effective options, preserving other args.
fn build_config_worker_args(
    raw_args: &[String],
    config: Option<&ManagedMountConfig>,
    path: &Path,
) -> Result<Vec<String>, Box<dyn Error>> {
    let path = path
        .to_str()
        .ok_or("managed mount config path is not valid UTF-8")?;
    let mut out = build_worker_args(raw_args);
    let config_index = out
        .iter()
        .position(|arg| arg == "--config" || arg.starts_with("--config="))
        .ok_or("managed mount configuration requires --config")?;
    if out[config_index] == "--config" {
        let value = out
            .get_mut(config_index + 1)
            .ok_or("managed --config requires a path")?;
        *value = path.to_string();
    } else {
        out[config_index] = format!("--config={path}");
    }
    let Some(config) = config else { return Ok(out) };
    for (enabled, flag) in [
        (config.allow_other, "--allow-other"),
        (config.read_only, "--read-only"),
    ] {
        if enabled && !out.iter().any(|arg| arg == flag) {
            let option_end = out.iter().position(|arg| arg == "--").unwrap_or(out.len());
            out.insert(option_end, flag.to_string());
        }
    }
    Ok(out)
}

// ---------------------------------------------------------------------------
// Process / mount helpers
// ---------------------------------------------------------------------------

fn pid_alive(pid: i32) -> bool {
    pid > 0 && unsafe { libc::kill(pid, 0) } == 0
}

/// Whether the process behind `pid` is still the program a managed pid file
/// was written for.
///
/// A managed pid file can outlive its process: once the kernel recycles the
/// pid for an unrelated same-uid process, a liveness-only check would make
/// `skillfs stop` / `--managed` SIGTERM/SIGKILL that process (issue #5065).
/// Following `/proc/<pid>/exe` identifies the running executable even after
/// unlinking. Comparing device/inode also accepts hard links and merged-/usr
/// aliases without trusting a shared basename. Unresolvable identity returns
/// `false` so the caller spares the pid and falls back to unmount-only reclaim.
fn pid_matches_program(pid: i32, recorded_program: &str) -> bool {
    ExecutableIdentity::read(recorded_program)
        .is_ok_and(|expected| pid_matches_identity(pid, expected))
}

fn pid_matches_identity(pid: i32, expected: ExecutableIdentity) -> bool {
    pid > 0
        && ExecutableIdentity::read(format!("/proc/{pid}/exe"))
            .is_ok_and(|actual| actual == expected)
}

/// Live AND identity-verified. A pid whose exe cannot be matched to the
/// recorded worker program is treated as gone everywhere a signal would go,
/// and its identity verification is retried on each wait tick so a slow
/// start (exe link not yet readable) is not permanently mistaken for a
/// mismatch.
fn process_live(pid: i32, state: Option<&ManagedState>) -> bool {
    pid_alive(pid) && matches_program(pid, state)
}

fn matches_program(pid: i32, state: Option<&ManagedState>) -> bool {
    match state {
        Some(state) => match state.worker_identity {
            Some(identity) => pid_matches_identity(pid, identity),
            None => pid_matches_program(pid, &state.worker_program),
        },
        // No readable state: the recorded program is unknown, so no pid can
        // be verified. Direct signaling and process waiting are disabled.
        None => false,
    }
}

fn send_signal(pid: i32, sig: i32) {
    if pid > 0 {
        unsafe {
            libc::kill(pid, sig);
        }
    }
}

fn read_pid(path: &Path) -> Option<i32> {
    std::fs::read_to_string(path)
        .ok()
        .and_then(|s| s.trim().parse::<i32>().ok())
}

fn write_pid(path: &Path, pid: u32) -> Result<(), Box<dyn Error>> {
    std::fs::write(path, format!("{pid}\n"))?;
    Ok(())
}

/// Observed state of a managed mountpoint.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum MountState {
    /// Present in `/proc/mounts` and a minimal access succeeds.
    Ready,
    /// Not present in `/proc/mounts`.
    NotMounted,
    /// Present in `/proc/mounts` but access fails with `ENOTCONN`
    /// ("Transport endpoint is not connected") — a dead FUSE endpoint, e.g.
    /// after the worker was `kill -9`ed.
    Stale,
    /// Present in `/proc/mounts` but access fails for some other reason.
    UnknownError,
}

/// How long to keep retrying unmount of a stale endpoint before giving up.
const UNMOUNT_TIMEOUT_MS: u64 = 3_000;

/// Whether the mountpoint currently appears in `/proc/mounts`. Matching is
/// byte-exact against the escape-decoded mount field (see
/// [`skillfs_fuse::proc_mounts`]): a lossy UTF-8 view would conflate a
/// mounted invalid-byte path with a different queried U+FFFD path.
pub fn is_mounted(mountpoint: &Path) -> bool {
    use std::os::unix::ffi::OsStrExt;
    let mounts = std::fs::read("/proc/mounts").unwrap_or_default();
    skillfs_fuse::proc_mounts::mounts_contain_target(&mounts, mountpoint.as_os_str().as_bytes())
}

/// Classify the mountpoint: distinguish a healthy mount from a dead FUSE
/// endpoint so recovery can unmount stale mounts before remounting.
pub fn classify_mount(mountpoint: &Path) -> MountState {
    if !is_mounted(mountpoint) {
        return MountState::NotMounted;
    }
    // Minimal access. A dead FUSE endpoint fails opendir with ENOTCONN.
    match std::fs::read_dir(mountpoint) {
        Ok(_) => MountState::Ready,
        Err(e) if e.raw_os_error() == Some(libc::ENOTCONN) => MountState::Stale,
        Err(_) => MountState::UnknownError,
    }
}

/// Readiness = mounted and a minimal readdir succeeds.
fn is_mount_ready(mountpoint: &Path) -> bool {
    classify_mount(mountpoint) == MountState::Ready
}

// A legacy worker's executable identity cannot identify an unnamed FUSE mount.
fn owned_mount_present(
    mountpoint: &Path,
    state: Option<&ManagedState>,
) -> Result<bool, Box<dyn Error>> {
    let state = state.filter(|s| {
        Path::new(&s.mountpoint) == mountpoint && s.instance_id == instance_id_for(mountpoint)
    });
    owned_mount_in(
        &std::fs::read("/proc/mounts")?,
        mountpoint,
        state.and_then(|s| s.fsname.as_deref()),
    )
}

fn owned_mount_in(
    mounts: &[u8],
    mountpoint: &Path,
    fsname: Option<&str>,
) -> Result<bool, Box<dyn Error>> {
    let mut mounts =
        skillfs_fuse::proc_mounts::sources_at(mounts, mountpoint.as_os_str().as_encoded_bytes());
    let Some((source, ty)) = mounts.next() else {
        return Ok(false);
    };
    // A path-based unmount cannot choose a particular layer of a stack.
    if mounts.next().is_none()
        && ty == b"fuse"
        && fsname.is_some_and(|name| source == name.as_bytes())
    {
        return Ok(true);
    }
    Err(format!(
        "cannot establish ownership of the filesystem at '{}'; verify the mount in its namespace before retiring it manually",
        mountpoint.display()
    )
    .into())
}

/// Authorize signal-triggered unmount against this worker's kernel source.
pub(super) fn worker_may_unmount(mountpoint: &Path) -> bool {
    let Some(name) = worker_fsname() else {
        return true;
    };
    let normalized = normalize_mountpoint(mountpoint);
    std::fs::read("/proc/mounts")
        .is_ok_and(|table| owned_mount_in(&table, &normalized, Some(&name)).unwrap_or(false))
}

fn unmount_once(mountpoint: &Path, state: Option<&ManagedState>) -> Result<bool, Box<dyn Error>> {
    for (program, args) in [("fusermount3", &["-u"][..]), ("umount", &[][..])] {
        if !owned_mount_present(mountpoint, state)? {
            return Ok(true);
        }
        let _ = std::process::Command::new(program)
            .args(args)
            .arg(mountpoint)
            .output();
    }
    Ok(!owned_mount_present(mountpoint, state)?)
}

fn clear_mount(mountpoint: &Path, state: Option<&ManagedState>) -> Result<(), Box<dyn Error>> {
    let deadline = Instant::now() + Duration::from_millis(UNMOUNT_TIMEOUT_MS);
    while !unmount_once(mountpoint, state)? {
        if Instant::now() >= deadline {
            return Err(format!("failed to unmount '{}'", mountpoint.display()).into());
        }
        std::thread::sleep(Duration::from_millis(100));
    }
    Ok(())
}

// ---------------------------------------------------------------------------
// Client: `skillfs mount --managed ...`
// ---------------------------------------------------------------------------

/// Whether the recorded state of a live managed instance matches the
/// requested mountpoint, input mode, roots and config-mode effective options.
///
/// Pure so the refusal can be tested without a live supervisor.
fn active_instance_matches(
    state: &ManagedState,
    source_norm: &Path,
    mountpoint_norm: &Path,
    mount_config: Option<&ManagedMountConfig>,
) -> bool {
    state.source == source_norm.to_string_lossy()
        && state.mountpoint == mountpoint_norm.to_string_lossy()
        && state.mount_config.as_ref() == mount_config
}

/// Entry point for a managed mount request. Validates the source, writes the
/// managed state, spawns a detached supervisor, and waits for readiness.
pub fn run_client(
    raw_args: &[String],
    source: &Path,
    mountpoint: &Path,
    mount_config: Option<ManagedMountConfig>,
    security_path: Option<&Path>,
) -> Result<(), Box<dyn Error>> {
    // Fast, client-side validation so operators get an immediate error
    // instead of a readiness timeout when the source is wrong. Deeper
    // validation still happens in the worker.
    let stale_in_place = source == mountpoint
        && source
            .metadata()
            .is_err_and(|e| e.raw_os_error() == Some(libc::ENOTCONN));
    if !stale_in_place && !source.exists() {
        return Err(format!("Source directory does not exist: {}", source.display()).into());
    }
    if !stale_in_place && !source.is_dir() {
        return Err(format!("Source is not a directory: {}", source.display()).into());
    }

    // Create the mountpoint up front (mirrors the compat-mode mount UX) so it
    // can be canonicalized into a stable instance id.
    if mountpoint.try_exists().is_ok_and(|exists| !exists) {
        std::fs::create_dir_all(mountpoint).map_err(|e| {
            format!(
                "failed to create mount point '{}': {e}",
                mountpoint.display()
            )
        })?;
    }

    let normalized = normalize_mountpoint(mountpoint);
    let source_norm = normalize_mountpoint(source);
    super::validate_source_location(&source_norm, &normalized)?;
    let instance_id = instance_id_for(&normalized);
    let paths = ManagedPaths::new(&instance_id);

    // Create/validate the private runtime dir before reading or writing any
    // pid/state files it holds.
    secure_runtime_dir()?;
    let _claim = paths.claim()?;
    let security = security_path
        .map(skillfs_core::startup_io::read_config)
        .transpose()?;
    let worker_args = if mount_config.is_some() || security.is_some() {
        build_config_worker_args(raw_args, mount_config.as_ref(), &paths.mount_config)?
    } else {
        build_worker_args(raw_args)
    };

    // A live supervisor PID owns this instance, even if the mount is
    // momentarily down during remount/backoff recovery. Never spawn a second
    // supervisor for the same instance: it would overwrite state and race the
    // incumbent over the mountpoint.
    if let Some(pid) = read_pid(&paths.supervisor_pid)
        .filter(|pid| Path::new(&format!("/proc/{pid}/exe")).exists())
    {
        let cwd = match std::fs::read_link(format!("/proc/{pid}/cwd")) {
            Ok(cwd) => Some(cwd),
            Err(e) if matches!(e.raw_os_error(), Some(libc::ENOENT | libc::ESRCH)) => None,
            Err(e) => return Err(format!("cannot read managed supervisor {pid} cwd: {e}").into()),
        };
        if let Some(cwd) = cwd {
            // The instance id is derived from the mountpoint, so a second
            // `--managed` request for the same mountpoint but a different
            // source resolves to this instance. Reporting it as "already
            // active" would leave the caller believing the new source is
            // served; refuse instead.
            //
            // The recorded state is the only proof of what the incumbent
            // serves, so a missing or corrupt state file must not be
            // skipped either: fail explicitly and leave the incumbent
            // running rather than vouching for an unverified source.
            let active = ManagedState::load(&paths.state).map_err(|e| {
                format!(
                    "managed supervisor (pid {pid}) is active for {} but its state \
                     cannot be read ({e}); run `skillfs stop {}` first",
                    normalized.display(),
                    normalized.display()
                )
            })?;
            if active.desired_state != DesiredState::Mounted
                || !active_instance_matches(
                    &active,
                    &source_norm,
                    &normalized,
                    mount_config.as_ref(),
                )
                || !options::matches(
                    &active,
                    &cwd,
                    &worker_args,
                    security.as_deref(),
                    &paths.mount_config,
                )?
            {
                return Err(format!(
                    "managed mount '{}' is already active from source '{}' (requested '{}'); \
                     source order, input mode, or effective options may differ; \
                     run `skillfs stop {}` first",
                    active.mountpoint,
                    active.source,
                    source_norm.display(),
                    normalized.display()
                )
                .into());
            }
            if owned_mount_present(&normalized, Some(&active))? && is_mount_ready(&normalized) {
                info!(
                    mountpoint = %normalized.display(),
                    supervisor_pid = pid,
                    "managed mount already active; nothing to do"
                );
                println!(
                    "skillfs: managed mount already active at {}",
                    normalized.display()
                );
                return Ok(());
            }
            // Supervisor alive but mount not ready yet — wait for it to
            // converge rather than starting a competing supervisor.
            let deadline = Instant::now() + Duration::from_millis(READY_TIMEOUT_MS);
            while Instant::now() < deadline {
                if !pid_alive(pid) {
                    break; // incumbent died; fall through to (re)start below
                }
                if owned_mount_present(&normalized, Some(&active))? && is_mount_ready(&normalized) {
                    println!(
                        "skillfs: managed mount ready at {} (stop with: skillfs stop {})",
                        normalized.display(),
                        normalized.display()
                    );
                    return Ok(());
                }
                std::thread::sleep(Duration::from_millis(100));
            }
            if pid_alive(pid) {
                return Err(format!(
                    "managed supervisor (pid {pid}) is active for {} but the mount is not ready; \
                     run 'skillfs stop {}' to recover before remounting",
                    normalized.display(),
                    normalized.display()
                )
                .into());
            }
            // Incumbent supervisor exited while we waited — safe to start fresh.
        }
    }

    // A killed supervisor can leave behind an orphan worker that still serves
    // the mount. Do not start a competing worker over it: terminate the orphan
    // and clear the mountpoint, then create a fresh supervised pair below.
    // The warn is gated on the same identity check teardown applies — a
    // recycled pid is not an orphan worker.
    if let Some(pid) = read_pid(&paths.worker_pid) {
        if pid_alive(pid)
            && ManagedState::load(&paths.state)
                .is_ok_and(|state| matches_program(pid, Some(&state)))
        {
            warn!(
                worker_pid = pid,
                mountpoint = %normalized.display(),
                "found orphan managed worker without a live supervisor; replacing it"
            );
        }
    }
    teardown_instance(&paths, &normalized)?;

    let worker_program = std::env::current_exe()
        .map_err(|e| format!("failed to resolve current executable: {e}"))?;
    let worker_identity = ExecutableIdentity::read("/proc/self/exe")
        .map_err(|e| format!("failed to identify current executable: {e}"))?;
    let state = ManagedState {
        schema_version: STATE_SCHEMA_VERSION,
        instance_id: instance_id.clone(),
        mountpoint: normalized.to_string_lossy().to_string(),
        source: source_norm.to_string_lossy().to_string(),
        mount_config,
        fsname: Some(format!(
            "skillfs-{}",
            std::fs::read_to_string("/proc/sys/kernel/random/uuid")?.trim()
        )),
        worker_program: worker_program.to_string_lossy().to_string(),
        worker_identity: Some(worker_identity),
        worker_args,
        desired_state: DesiredState::Mounted,
    };
    if let Some(config) = &state.mount_config {
        save_mount_config(config, &normalized, &paths.mount_config)?;
    } else if let Some(raw) = security {
        write_staged(&paths.mount_config, &raw, &STATE_STAGING_SEQUENCE)?;
    }
    if let Err(error) = state.save(&paths.state) {
        let _ = std::fs::remove_file(&paths.mount_config);
        return Err(error);
    }

    if let Err(error) = spawn_supervisor(&worker_program, &instance_id, &paths) {
        let _ = std::fs::remove_file(&paths.state);
        let _ = std::fs::remove_file(&paths.mount_config);
        return Err(error);
    }

    // Wait for readiness.
    let deadline = Instant::now() + Duration::from_millis(READY_TIMEOUT_MS);
    loop {
        match owned_mount_present(&normalized, Some(&state)) {
            Err(error) => {
                // The supervisor also verifies the endpoint before spawning a
                // replacement. Clear its desired state without touching the occupant.
                let mut stopped = state;
                stopped.desired_state = DesiredState::Stopped;
                stopped.save(&paths.state)?;
                return Err(error);
            }
            Ok(true) if is_mount_ready(&normalized) => {
                info!(
                    mountpoint = %normalized.display(),
                    instance = %instance_id,
                    "managed mount ready"
                );
                println!(
                    "skillfs: managed mount ready at {} (stop with: skillfs stop {})",
                    normalized.display(),
                    normalized.display()
                );
                return Ok(());
            }
            Ok(_) => {}
        }
        // If the supervisor died before the mount came up, surface the
        // worker log so the failure is diagnosable.
        if let Some(pid) = read_pid(&paths.supervisor_pid) {
            if !pid_alive(pid) {
                break;
            }
        }
        // State is published before spawning the supervisor, so both files
        // disappearing means cleanup, not the initial window before PID write.
        if matches!(paths.supervisor_pid.try_exists(), Ok(false))
            && matches!(paths.state.try_exists(), Ok(false))
        {
            break;
        }
        if Instant::now() >= deadline {
            break;
        }
        std::thread::sleep(Duration::from_millis(100));
    }

    // Readiness failed (timeout, or the supervisor died before the mount came
    // up). Capture the worker log before cleanup, then tear down the supervisor
    // we just spawned so it does not keep retrying in the background after we
    // return an error.
    let worker_log = std::fs::read_to_string(&paths.worker_log).unwrap_or_default();
    let mut tail_lines: Vec<&str> = worker_log.lines().rev().take(20).collect();
    tail_lines.reverse();
    let tail = tail_lines.join("\n");

    if let Err(e) = teardown_instance(&paths, &normalized) {
        warn!(error = %e, "failed to clean up after managed mount startup failure");
    }

    Err(format!(
        "managed mount did not become ready within {}ms; supervisor stopped.\n\
         --- worker log tail ---\n{}",
        READY_TIMEOUT_MS, tail
    )
    .into())
}

/// Spawn the supervisor detached in its own session so a restart of the
/// caller's process group does not tear it down.
fn spawn_supervisor(
    program: &Path,
    instance_id: &str,
    paths: &ManagedPaths,
) -> Result<(), Box<dyn Error>> {
    use std::os::unix::process::CommandExt;

    let sup_log = std::fs::OpenOptions::new()
        .create(true)
        .append(true)
        .open(&paths.supervisor_log)
        .map_err(|e| {
            format!(
                "failed to open supervisor log '{}': {e}",
                paths.supervisor_log.display()
            )
        })?;
    let sup_log_err = sup_log.try_clone()?;

    let mut cmd = std::process::Command::new(program);
    cmd.arg("supervise")
        .arg("--instance")
        .arg(instance_id)
        .stdin(std::process::Stdio::null())
        .stdout(std::process::Stdio::from(sup_log))
        .stderr(std::process::Stdio::from(sup_log_err));

    // Detach: new session + new process group, no controlling terminal.
    unsafe {
        cmd.pre_exec(|| {
            if libc::setsid() == -1 {
                return Err(std::io::Error::last_os_error());
            }
            Ok(())
        });
    }

    let child = cmd
        .spawn()
        .map_err(|e| format!("failed to spawn supervisor: {e}"))?;
    info!(
        supervisor_pid = child.id(),
        instance = %instance_id,
        "spawned detached managed supervisor"
    );
    Ok(())
}

// ---------------------------------------------------------------------------
// Supervisor: `skillfs supervise --instance <id>`
// ---------------------------------------------------------------------------

static SHUTDOWN: AtomicBool = AtomicBool::new(false);

extern "C" fn handle_term(_sig: i32) {
    SHUTDOWN.store(true, Ordering::SeqCst);
}

fn install_term_handler() {
    let handler = handle_term as extern "C" fn(i32) as *const () as libc::sighandler_t;
    unsafe {
        libc::signal(libc::SIGTERM, handler);
        libc::signal(libc::SIGINT, handler);
    }
}

/// Entry point for the detached supervisor process.
pub fn run_supervisor(instance_id: &str) -> Result<(), Box<dyn Error>> {
    let paths = ManagedPaths::new(instance_id);
    secure_runtime_dir()?;
    let state = ManagedState::load(&paths.state)
        .map_err(|e| format!("failed to load managed state for '{instance_id}': {e}"))?;
    let mountpoint = PathBuf::from(&state.mountpoint);

    write_pid(&paths.supervisor_pid, std::process::id())
        .inspect_err(|_| finish(&paths, &mountpoint))?;
    install_term_handler();
    info!(
        instance = %instance_id,
        mountpoint = %mountpoint.display(),
        "managed supervisor started"
    );

    let mut backoff_ms = INITIAL_BACKOFF_MS;
    let mut fast_failures: u32 = 0;

    loop {
        if SHUTDOWN.load(Ordering::SeqCst) {
            break;
        }
        if current_desired_state(&paths.state) == DesiredState::Stopped {
            break;
        }

        // Only start a replacement on a free endpoint. The previous worker's
        // stale mount is removed below before the next iteration.
        if owned_mount_present(&mountpoint, Some(&state))? {
            return Err(format!(
                "managed mountpoint '{}' is still occupied",
                mountpoint.display()
            )
            .into());
        }
        backing::recover(&paths, &mountpoint)?;
        let worker_out = std::fs::OpenOptions::new()
            .create(true)
            .append(true)
            .open(&paths.worker_log)
            .map_err(|e| format!("failed to open worker log: {e}"))
            .inspect_err(|_| finish(&paths, &mountpoint))?;
        let worker_err = worker_out
            .try_clone()
            .inspect_err(|_| finish(&paths, &mountpoint))?;

        let start = Instant::now();
        let mut child = std::process::Command::new(&state.worker_program)
            .args(&state.worker_args)
            .env(live::INSTANCE_ENV, instance_id)
            .env(FSNAME_ENV, state.fsname.as_deref().unwrap_or(""))
            .stdin(std::process::Stdio::null())
            .stdout(std::process::Stdio::from(worker_out))
            .stderr(std::process::Stdio::from(worker_err))
            .spawn()
            .map_err(|e| format!("failed to spawn worker: {e}"))
            .inspect_err(|_| finish(&paths, &mountpoint))?;
        let worker_pid = child.id();
        // teardown_instance uses this file to signal the worker directly when
        // the supervisor is gone. A missing file loses only that fallback:
        // clear_mount() in teardown still unmounts, and a successful unmount
        // makes the FUSE loop return and the worker exit — so the worker is
        // orphaned only when unmount also fails or the worker is stuck. The
        // warn makes the lost fallback visible for diagnosing that case.
        if let Err(error) = write_pid(&paths.worker_pid, worker_pid) {
            warn!(
                error = %error,
                "failed to write worker pid file; stop cannot signal this worker directly if the supervisor dies"
            );
        }
        info!(worker_pid, "managed worker started");

        // Wait for the worker, watching for shutdown.
        loop {
            if SHUTDOWN.load(Ordering::SeqCst)
                || current_desired_state(&paths.state) == DesiredState::Stopped
            {
                info!(
                    worker_pid,
                    "stopping managed worker (desired state cleared)"
                );
                let mut stopped = state.clone();
                stopped.desired_state = DesiredState::Stopped;
                stopped.save(&paths.state)?;
                send_signal(worker_pid as i32, libc::SIGTERM);
                if let Err(e) = wait_for_shutdown(&mountpoint, Some(&state), || {
                    child.try_wait().map(|status| status.is_some())
                }) {
                    // The worker owns the backing root. Keep it and its PID
                    // available to a later stop until the FUSE session exits.
                    warn!(error = %e, "managed worker awaiting a stop retry");
                    // A retry can signal this worker directly from its retained
                    // PID. Drop the child handle without terminating the owner.
                    std::fs::remove_file(&paths.supervisor_pid)?;
                    return Err(e);
                }
                let _ = std::fs::remove_file(&paths.worker_pid);
                finish(&paths, &mountpoint);
                return Ok(());
            }
            match child.try_wait() {
                Ok(Some(status)) => {
                    warn!(worker_pid, ?status, "managed worker exited");
                    break;
                }
                Ok(None) => std::thread::sleep(Duration::from_millis(WORKER_POLL_MS)),
                Err(e) => {
                    warn!(error = %e, "error waiting on managed worker");
                    break;
                }
            }
        }
        let _ = std::fs::remove_file(&paths.worker_pid);

        // Worker exited on its own. Decide whether to remount.
        if SHUTDOWN.load(Ordering::SeqCst)
            || current_desired_state(&paths.state) == DesiredState::Stopped
        {
            break;
        }

        // A `kill -9`ed worker leaves a dead FUSE endpoint behind: the
        // mountpoint is still listed in /proc/mounts but every access returns
        // ENOTCONN ("Transport endpoint is not connected"). The replacement
        // worker cannot mount over it, so unmount the stale endpoint before
        // remounting.
        match classify_mount(&mountpoint) {
            MountState::Stale | MountState::UnknownError => {
                warn!(
                    mountpoint = %mountpoint.display(),
                    "detected stale FUSE mount after worker exit; clearing before remount"
                );
                if let Err(e) = clear_mount(&mountpoint, Some(&state)) {
                    warn!(
                        error = %e,
                        "failed to clear stale mount; remount may fail this cycle"
                    );
                }
            }
            MountState::Ready | MountState::NotMounted => {}
        }

        if start.elapsed() >= Duration::from_secs(STABLE_RUN_SECS) {
            // The worker ran long enough to be a healthy mount; this exit is not
            // part of a crash loop, so reset both the backoff and the counter.
            backoff_ms = INITIAL_BACKOFF_MS;
            fast_failures = 0;
        } else {
            fast_failures += 1;
            if fast_failures >= MAX_FAST_FAILURES {
                warn!(
                    fast_failures,
                    stable_run_secs = STABLE_RUN_SECS,
                    mountpoint = %mountpoint.display(),
                    "managed worker keeps failing fast; giving up crash-loop remount"
                );
                // Best-effort persistence of the stopped marker. A failure
                // here is not itself a resurrection: finish() below deletes
                // the state file, and current_desired_state() treats a
                // missing or unreadable state as Stopped, so the common
                // path still converges. The log makes the swallowed error
                // visible so operators can see when the marker was not
                // written; only a stale pre-Mounted state that survives
                // cleanup could mislead a later start.
                match ManagedState::load(&paths.state) {
                    Ok(mut state) => {
                        state.desired_state = DesiredState::Stopped;
                        if let Err(error) = state.save(&paths.state) {
                            warn!(
                                error = %error,
                                "failed to persist stopped marker; the state file may be stale"
                            );
                        }
                    }
                    Err(error) => {
                        warn!(
                            error = %error,
                            "failed to load state for stopped marker; treating as stopped"
                        );
                    }
                }
                break;
            }
        }
        info!(
            backoff_ms,
            fast_failures, "managed worker exited unexpectedly; remounting after backoff"
        );
        // Sleep in small slices so shutdown is responsive during backoff.
        let backoff_deadline = Instant::now() + Duration::from_millis(backoff_ms);
        while Instant::now() < backoff_deadline {
            if SHUTDOWN.load(Ordering::SeqCst) {
                break;
            }
            std::thread::sleep(Duration::from_millis(50));
        }
        backoff_ms = (backoff_ms.saturating_mul(2)).min(MAX_BACKOFF_MS);
    }

    // No worker is alive on this path (shutdown during backoff or crash-loop
    // exhaustion), so only a stale endpoint can need cleanup.
    if let Err(e) = clear_mount(&mountpoint, Some(&state)) {
        warn!(error = %e, "failed to unmount during supervisor cleanup");
    }
    finish(&paths, &mountpoint);
    Ok(())
}

fn current_desired_state(state_path: &Path) -> DesiredState {
    // A missing/unreadable state file means the instance was torn down; treat
    // it as stopped so the supervisor exits rather than remounting forever.
    ManagedState::load(state_path)
        .map(|s| s.desired_state)
        .unwrap_or(DesiredState::Stopped)
}

// Keep retrying while the worker owns backing cleanup. After a successful
// unmount, wait only for its exit; never unmount after forcing that owner out.
fn wait_for_shutdown(
    mountpoint: &Path,
    state: Option<&ManagedState>,
    mut exited: impl FnMut() -> std::io::Result<bool>,
) -> Result<(), Box<dyn Error>> {
    let deadline = Instant::now() + Duration::from_millis(STOP_TIMEOUT_MS);
    let mut unmounted = false;
    loop {
        let processes_gone = exited()?;
        if !unmounted {
            unmounted = unmount_once(mountpoint, state)?;
        }
        if unmounted && processes_gone {
            return Ok(());
        }
        if Instant::now() >= deadline {
            return if unmounted {
                Err(format!(
                    "FUSE at '{}' is unmounted but worker shutdown is still in progress; \
                     inspect the worker log for a busy backing root, release its holders and retry stop",
                    mountpoint.display()
                )
                .into())
            } else {
                Err(format!(
                    "failed to unmount '{}' via fusermount3 and umount",
                    mountpoint.display()
                )
                .into())
            };
        }
        std::thread::sleep(Duration::from_millis(100));
    }
}

/// Remove runtime files only after the mount table confirms unmount.
/// The mount-table read is explicit so unreadable tables cannot mean absence.
fn remove_instance_files(
    paths: &ManagedPaths,
    mountpoint: &Path,
    mounts: std::io::Result<Vec<u8>>,
) -> Result<(), Box<dyn Error>> {
    use std::os::unix::ffi::OsStrExt;
    if !mounts.is_ok_and(|mounts| {
        !skillfs_fuse::proc_mounts::mounts_contain_target(
            &mounts,
            mountpoint.as_os_str().as_bytes(),
        )
    }) {
        if let Ok(mut state) = ManagedState::load(&paths.state) {
            state.desired_state = DesiredState::Stopped;
            state.save(&paths.state)?;
        }
        return Err(format!(
            "cannot confirm unmount of '{}'; managed state retained",
            mountpoint.display()
        )
        .into());
    }
    backing::recover(paths, mountpoint)?;
    let _ = std::fs::remove_file(&paths.worker_pid);
    let _ = std::fs::remove_file(&paths.state);
    let _ = std::fs::remove_file(&paths.mount_config);
    let _ = std::fs::remove_file(paths.listing());
    let _ = std::fs::remove_file(&paths.supervisor_pid);
    Ok(())
}

/// Remove instance state after worker shutdown or crash-loop exhaustion.
fn finish(paths: &ManagedPaths, mountpoint: &Path) {
    if let Err(error) = remove_instance_files(paths, mountpoint, std::fs::read("/proc/mounts")) {
        warn!(%error, "managed supervisor retained state for a later stop");
    }
    info!(mountpoint = %mountpoint.display(), "managed supervisor exiting");
}

// ---------------------------------------------------------------------------
// Stop: `skillfs stop <MOUNTPOINT>`
// ---------------------------------------------------------------------------

/// Tear down a managed instance: mark it stopped, signal the supervisor
/// (falling back to the worker), unmount, wait for exit, and remove residual
/// pid/state files. Returns the unmount result so callers can surface a cleanup
/// failure; every other step is best-effort.
///
/// Shared by `stop` and by the client's startup-abort path so neither has to
/// duplicate the signal/unmount/wait sequence.
fn teardown_instance(paths: &ManagedPaths, mountpoint: &Path) -> Result<(), Box<dyn Error>> {
    let state = ManagedState::load(&paths.state).ok();
    owned_mount_present(mountpoint, state.as_ref())?;
    teardown_instance_with_shutdown(
        paths,
        mountpoint,
        |processes_gone| wait_for_shutdown(mountpoint, state.as_ref(), || Ok(processes_gone())),
        || std::fs::read("/proc/mounts"),
    )
}

// Inject only the shutdown outcome and final mount-table read so tests exercise
// the same stopped marker and cleanup gates without a live FUSE mount.
fn teardown_instance_with_shutdown(
    paths: &ManagedPaths,
    mountpoint: &Path,
    shutdown: impl FnOnce(&dyn Fn() -> bool) -> Result<(), Box<dyn Error>>,
    read_mounts: impl FnOnce() -> std::io::Result<Vec<u8>>,
) -> Result<(), Box<dyn Error>> {
    // Clear desired state first so the supervisor will not remount even if a
    // remount races with our signal.
    if let Ok(mut state) = ManagedState::load(&paths.state) {
        state.desired_state = DesiredState::Stopped;
        state.save(&paths.state)?;
    }

    // Prefer signaling the supervisor: it owns the worker and unmounts it
    // cleanly. Fall back to signaling the worker directly. Recorded pids are
    // only signaled when their /proc identity still matches the recorded
    // worker program — a recycled pid belongs to an unrelated process.
    let state = ManagedState::load(&paths.state).ok();
    let signaled = |pid: i32| -> bool { process_live(pid, state.as_ref()) };
    let sup_pid = read_pid(&paths.supervisor_pid);
    let worker_pid = read_pid(&paths.worker_pid);

    if let Some(pid) = sup_pid {
        if signaled(pid) {
            info!(supervisor_pid = pid, "stopping managed supervisor");
            send_signal(pid, libc::SIGTERM);
        }
    }
    // The fallback keys on the verified-supervisor predicate, not raw
    // liveness: an identity-mismatched (recycled) supervisor pid counts as
    // absent, so the worker still gets its graceful TERM.
    if sup_pid.is_none_or(|p| !process_live(p, state.as_ref())) {
        if let Some(pid) = worker_pid {
            if signaled(pid) {
                info!(worker_pid = pid, "stopping managed worker directly");
                send_signal(pid, libc::SIGTERM);
            }
        }
    }

    let processes_gone = || {
        sup_pid.is_none_or(|p| !process_live(p, state.as_ref()))
            && worker_pid.is_none_or(|p| !process_live(p, state.as_ref()))
    };
    shutdown(&processes_gone)?;
    remove_instance_files(paths, mountpoint, read_mounts())
}

/// Entry point for `skillfs stop`. Clears the desired state, terminates the
/// managed supervisor/worker, and unmounts. Idempotent: tolerates an
/// already-unmounted mount and a missing managed instance.
pub fn run_stop(mountpoint: &Path) -> Result<(), Box<dyn Error>> {
    let normalized = normalize_mountpoint(mountpoint);
    let instance_id = instance_id_for(&normalized);
    let paths = ManagedPaths::new(&instance_id);
    secure_runtime_dir()?;
    let _claim = paths.claim()?;
    if !paths.state.try_exists()? {
        owned_mount_present(&normalized, None)?;
        remove_instance_files(&paths, &normalized, std::fs::read("/proc/mounts"))?;
        println!(
            "skillfs: no managed mount at {} (already stopped)",
            normalized.display()
        );
        return Ok(());
    }

    teardown_instance(&paths, &normalized)?;
    println!("skillfs: stopped managed mount at {}", normalized.display());
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::os::unix::process::ExitStatusExt;

    /// Readiness handshake for stand-in children: spin until the child's
    /// `/proc/<pid>/exe` matches the recorded program. Readability alone is
    /// not enough — during startup the link briefly points at the test
    /// executable before the `execve` into the stand-in completes, and a
    /// readiness check that only tests readability lets teardown's
    /// identity gate see the wrong program, refuse to signal, and leave
    /// the reap loop to time out (single-CPU scheduling makes this
    /// reproducible). Bounded so a pathological environment fails the
    /// test instead of hanging it.
    fn wait_until_program_matches(pid: i32, recorded_program: &str) {
        for _ in 0..100 {
            if pid_matches_program(pid, recorded_program) {
                return;
            }
            std::thread::sleep(Duration::from_millis(10));
        }
        panic!("child {pid} never matched the recorded program {recorded_program}");
    }

    #[test]
    fn instance_id_is_stable_for_same_path() {
        let p = Path::new("/tmp/skillfs-test-mount");
        let a = instance_id_for(p);
        let b = instance_id_for(p);
        assert_eq!(a, b, "instance id must be deterministic");
    }

    /// A live supervisor pid with a missing or corrupt state file must
    /// fail the request with the explicit state error instead of falling
    /// through to an "already active" success: the state is the only
    /// proof of which source the incumbent serves. (Previously a ready
    /// mount with unreadable state reported success.)
    #[test]
    fn unreadable_incumbent_state_fails_instead_of_already_active() {
        let source = tempfile::tempdir().expect("source tempdir");
        let mountpoint = tempfile::tempdir().expect("mountpoint tempdir");
        let normalized = normalize_mountpoint(mountpoint.path());
        let paths = ManagedPaths::new(&instance_id_for(&normalized));
        secure_runtime_dir().expect("runtime dir");
        // The test process itself plays the live supervisor: its pid is
        // alive by definition.
        std::fs::write(&paths.supervisor_pid, std::process::id().to_string())
            .expect("write supervisor pid");

        let err = run_client(&[], source.path(), mountpoint.path(), None, None)
            .expect_err("a missing state file must fail the request");
        let msg = err.to_string();
        assert!(
            msg.contains("state cannot be read") && msg.contains("skillfs stop"),
            "expected the explicit state-read failure, got: {msg}"
        );

        // Corrupt state fails the same way, without touching the
        // incumbent.
        std::fs::write(&paths.state, "{not json").expect("write corrupt state");
        let err = run_client(&[], source.path(), mountpoint.path(), None, None)
            .expect_err("a corrupt state file must fail the request");
        assert!(
            err.to_string().contains("state cannot be read"),
            "expected the explicit state-read failure, got: {err}"
        );

        std::fs::remove_file(&paths.supervisor_pid).ok();
        std::fs::remove_file(&paths.state).ok();
    }

    #[test]
    fn instance_id_differs_for_different_paths() {
        let a = instance_id_for(Path::new("/tmp/mount-a"));
        let b = instance_id_for(Path::new("/tmp/mount-b"));
        assert_ne!(a, b);
    }

    #[test]
    fn is_mounted_matches_escaped_and_invalid_byte_paths() {
        // The matcher lives in skillfs_fuse::proc_mounts (unit-tested there);
        // this pins the wiring: escaped mountpoints match their real path and
        // an invalid-byte mount never collides with a U+FFFD query.
        let mounts = b"fuse.skillfs /mnt/my\\040skills fuse.skillfs rw 0 0\nfuse.skillfs /mnt/\xff fuse.skillfs rw 0 0\n";
        assert!(skillfs_fuse::proc_mounts::mounts_contain_target(
            mounts,
            b"/mnt/my skills"
        ));
        assert!(!skillfs_fuse::proc_mounts::mounts_contain_target(
            mounts,
            "/mnt/\u{FFFD}".as_bytes()
        ));
        assert!(skillfs_fuse::proc_mounts::mounts_contain_target(
            mounts,
            b"/mnt/\xff"
        ));
    }

    #[test]
    fn instance_id_includes_sanitized_basename() {
        let id = instance_id_for(Path::new("/var/run/my.mount point"));
        // Non-alphanumerics in the basename become dashes.
        assert!(id.starts_with("my-mount-point-"), "got: {id}");
    }

    #[test]
    fn instance_id_never_leads_with_a_dash() {
        // A dot-prefixed mountpoint — the shape every test harness tempdir
        // has — used to sanitize to a leading dash, which the supervisor's
        // `--instance` argument rejected as an option-looking value: the
        // supervisor died before writing its pid file and the client
        // reported a readiness timeout with an empty worker log.
        let id = instance_id_for(Path::new("/tmp/.tmpAbCdEf"));
        assert!(
            id.starts_with("tmpAbCdEf-"),
            "the dot must not become a leading dash, got: {id}"
        );
        assert!(
            id.chars().next().is_some_and(|c| c.is_ascii_alphanumeric()),
            "ids are argv values and file-name prefixes; they must start alphanumeric, got: {id}"
        );
        // A basename of only non-alphanumerics still yields the root
        // fallback, and uniqueness rides on the path hash either way.
        let dots = instance_id_for(Path::new("/tmp/..."));
        assert!(dots.starts_with("root-"), "got: {dots}");
    }

    #[test]
    fn instance_id_preserves_the_legacy_underscore_prefix() {
        // Ids that never started with a dash were always valid
        // `--instance` values and runtime file-name prefixes, so a live
        // supervisor may be sitting on their state/pid files when the
        // binary is upgraded. Stripping the leading underscore as well
        // would rename the instance across the upgrade: `stop` would miss
        // the incumbent's files and report success while the old
        // supervisor kept running (free to remount later), and a new
        // `mount --managed` would race a competing supervisor. Only the
        // leading dash — the one shape that never worked — is stripped.
        let id = instance_id_for(Path::new("/mnt/_skills"));
        assert!(id.starts_with("_skills-"), "got: {id}");
        // A legacy-valid id that already mixes allowed non-alphanumerics
        // must survive verbatim too.
        let mixed = instance_id_for(Path::new("/mnt/_-skills"));
        assert!(mixed.starts_with("_-skills-"), "got: {mixed}");
    }

    #[test]
    fn build_worker_args_drops_managed_and_adds_foreground() {
        let raw = vec![
            "mount".to_string(),
            "/src".to_string(),
            "/mnt".to_string(),
            "--managed".to_string(),
        ];
        let out = build_worker_args(&raw);
        assert!(!out.iter().any(|a| a == "--managed"));
        assert_eq!(out, vec!["mount", "--foreground", "/src", "/mnt"]);
    }

    #[test]
    fn build_worker_args_keeps_existing_foreground_without_duplicating() {
        let raw = vec![
            "mount".to_string(),
            "--foreground".to_string(),
            "/src".to_string(),
            "/mnt".to_string(),
            "--managed".to_string(),
        ];
        let out = build_worker_args(&raw);
        assert_eq!(out.iter().filter(|a| *a == "--foreground").count(), 1);
        assert!(!out.iter().any(|a| a == "--managed"));
    }

    #[test]
    fn build_worker_args_preserves_other_flags() {
        let raw = vec![
            "mount".to_string(),
            "/src".to_string(),
            "/mnt".to_string(),
            "--managed".to_string(),
            "--security-mode".to_string(),
            "--audit-log".to_string(),
            "/var/log/a.jsonl".to_string(),
        ];
        let out = build_worker_args(&raw);
        assert!(out.iter().any(|a| a == "--security-mode"));
        assert!(out.iter().any(|a| a == "--audit-log"));
        assert!(out.iter().any(|a| a == "/var/log/a.jsonl"));
    }

    #[test]
    fn config_worker_args_freeze_both_config_forms_and_effective_options() {
        let config = ManagedMountConfig {
            packages: vec![],
            sources: vec![PathBuf::from("/a"), PathBuf::from("/b")],
            allow_other: true,
            read_only: true,
        };
        for config_args in [
            vec!["--config", "/original.toml"],
            vec!["--config=/original.toml"],
        ] {
            let raw: Vec<String> = [
                vec!["--verbose", "mount", "--managed", "--allow-other"],
                config_args,
                vec!["--log-file", "/logs/worker-{pid}.log", "--"],
            ]
            .concat()
            .into_iter()
            .map(String::from)
            .collect();
            let args = build_config_worker_args(&raw, Some(&config), Path::new("/resolved.toml"))
                .expect("resolved worker args");
            assert!(!args.iter().any(|arg| arg.contains("original.toml")));
            assert!(args.iter().any(|arg| arg.contains("/resolved.toml")));
            for flag in ["--foreground", "--allow-other", "--read-only", "--verbose"] {
                assert_eq!(args.iter().filter(|arg| arg.as_str() == flag).count(), 1);
            }
            assert_eq!(args.last().map(String::as_str), Some("--"));
            assert!(
                args.windows(2)
                    .any(|args| { args == ["--log-file", "/logs/worker-{pid}.log"] })
            );
        }
    }

    #[test]
    fn resolved_mount_config_survives_original_edits_and_deletion() {
        let dir = tempfile::tempdir().expect("config tempdir");
        let source = dir.path().join("source");
        std::fs::create_dir(&source).expect("source directory");
        let original = dir.path().join("original.toml");
        let resolved = dir.path().join("resolved.toml");
        let input = super::super::mount_file::MountFile {
            mountpoint: dir.path().join("mount"),
            packages: vec![],
            sources: vec![source.clone(), source],
        };
        std::fs::write(&original, toml::to_string(&input).expect("input TOML"))
            .expect("write original");
        let file = super::super::mount_file::load(&original)
            .expect("load original")
            .expect("mount config")
            .validate()
            .expect("validated config");
        assert_eq!(file.sources.len(), 1, "canonical duplicates collapse");
        let config = ManagedMountConfig {
            packages: vec![],
            sources: file.sources.clone(),
            allow_other: false,
            read_only: false,
        };
        save_mount_config(&config, &file.mountpoint, &resolved).expect("save resolved config");
        for delete in [false, true] {
            if delete {
                std::fs::remove_file(&original).expect("delete original config");
            } else {
                std::fs::write(&original, "invalid replacement config").expect("edit original");
            }
            let replay = super::super::mount_file::load(&resolved)
                .expect("read frozen config")
                .expect("frozen mount config");
            assert_eq!(replay.mountpoint, file.mountpoint);
            assert_eq!(replay.sources, file.sources);
        }
    }

    #[test]
    fn state_round_trips_through_disk() {
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("state.json");
        let state = ManagedState {
            schema_version: STATE_SCHEMA_VERSION,
            instance_id: "mnt-000000000000dead".to_string(),
            mountpoint: "/mnt/skillfs".to_string(),
            source: "/srv/skills".to_string(),
            mount_config: None,
            fsname: None,
            worker_program: "/usr/bin/skillfs".to_string(),
            worker_identity: Some(ExecutableIdentity {
                device: 1,
                inode: 2,
            }),
            worker_args: vec![
                "mount".to_string(),
                "--foreground".to_string(),
                "/srv/skills".to_string(),
                "/mnt/skillfs".to_string(),
            ],
            desired_state: DesiredState::Mounted,
        };
        state.save(&path).unwrap();
        let loaded = ManagedState::load(&path).unwrap();
        assert_eq!(loaded.instance_id, state.instance_id);
        assert_eq!(loaded.desired_state, DesiredState::Mounted);
        assert_eq!(loaded.worker_args, state.worker_args);
        assert_eq!(loaded.worker_identity, state.worker_identity);
    }

    #[test]
    fn desired_state_serializes_lowercase() {
        let json = serde_json::to_string(&DesiredState::Stopped).unwrap();
        assert_eq!(json, "\"stopped\"");
        let parsed: DesiredState = serde_json::from_str("\"mounted\"").unwrap();
        assert_eq!(parsed, DesiredState::Mounted);
    }

    fn sample_state(instance_id: &str) -> ManagedState {
        ManagedState {
            schema_version: STATE_SCHEMA_VERSION,
            instance_id: instance_id.to_string(),
            mountpoint: "/mnt/skillfs".to_string(),
            source: "/srv/skills".to_string(),
            mount_config: None,
            fsname: None,
            worker_program: "/usr/bin/skillfs".to_string(),
            worker_identity: None,
            worker_args: vec![
                "mount".to_string(),
                "--foreground".to_string(),
                "/srv/skills".to_string(),
                "/mnt/skillfs".to_string(),
            ],
            desired_state: DesiredState::Mounted,
        }
    }

    #[test]
    fn managed_claim_excludes_clients_until_drop() {
        let runtime = tempfile::tempdir().unwrap();
        let paths = ManagedPaths::in_directory(runtime.path(), "mount");
        let claim = paths.claim().unwrap();
        assert!(paths.claim().is_err());
        drop(claim);
        assert!(paths.claim().is_ok());
    }

    #[test]
    fn managed_claim_releases_lock_with_an_inherited_descriptor() {
        let runtime = tempfile::tempdir().unwrap();
        let paths = ManagedPaths::in_directory(runtime.path(), "mount");
        let claim = paths.claim().unwrap();
        // A duplicate shares the open file description just like a forked child.
        let inherited = claim.0.try_clone().unwrap();
        assert!(paths.claim().is_err());
        drop(claim);
        let next = paths
            .claim()
            .expect("claim released while descriptor is open");
        drop(inherited);
        assert!(
            paths.claim().is_err(),
            "closing the old descriptor unlocked a new claim"
        );
        drop(next);
        assert!(paths.claim().is_ok());
    }

    #[test]
    fn managed_ownership_requires_state_and_the_matching_fuse_source() {
        let path = Path::new("/mnt/skillfs");
        let own = b"skillfs-instance /mnt/skillfs fuse rw 0 0\n";
        let name = Some("skillfs-instance");
        assert!(owned_mount_in(own, path, name).unwrap());
        assert!(owned_mount_in(own, path, None).is_err());
        assert!(!owned_mount_in(b"", path, name).unwrap());
        let legacy = b"/dev/fuse /mnt/skillfs fuse rw 0 0\n";
        assert!(owned_mount_in(legacy, path, None).is_err());
        assert!(owned_mount_in(legacy, path, name).is_err());
        for other in [
            b"tmpfs /mnt/skillfs tmpfs rw 0 0\n".as_slice(),
            b"other /mnt/skillfs fuse rw 0 0\n",
        ] {
            for stack in [
                [own.as_slice(), other].concat(),
                [other, own.as_slice()].concat(),
            ] {
                assert!(owned_mount_in(&stack, path, name).is_err());
            }
            assert!(owned_mount_in(other, path, None).is_err());
        }
    }

    #[test]
    fn legacy_state_without_config_identity_remains_positional() {
        let mut legacy = sample_state("legacy");
        let json = serde_json::to_string(&legacy).expect("legacy JSON");
        assert!(!json.contains("mount_config"));
        assert!(!json.contains("worker_identity"));
        legacy = serde_json::from_str(&json).expect("read old state shape");
        assert!(legacy.mount_config.is_none());
        assert!(legacy.worker_identity.is_none());
        // The source/mount identity is independent of positional worker options.
        legacy.worker_args.push("--allow-other".to_string());
        legacy.worker_args.push("--read-only".to_string());
        assert!(active_instance_matches(
            &legacy,
            Path::new("/srv/skills"),
            Path::new("/mnt/skillfs"),
            None,
        ));
        let config = ManagedMountConfig {
            packages: vec![],
            sources: vec![PathBuf::from("/srv/skills")],
            allow_other: false,
            read_only: false,
        };
        assert!(!active_instance_matches(
            &legacy,
            Path::new("/srv/skills"),
            Path::new("/mnt/skillfs"),
            Some(&config),
        ));
    }

    #[test]
    fn config_identity_includes_order_mode_and_effective_options() {
        let mut state = sample_state("config");
        let config = ManagedMountConfig {
            packages: vec![],
            sources: vec![PathBuf::from("/srv/skills"), PathBuf::from("/srv/extra")],
            allow_other: false,
            read_only: true,
        };
        state.mount_config = Some(config.clone());
        let matches = |request: Option<&ManagedMountConfig>| {
            active_instance_matches(
                &state,
                Path::new("/srv/skills"),
                Path::new("/mnt/skillfs"),
                request,
            )
        };
        assert!(matches(Some(&config)));
        assert!(!matches(None));
        let mut changed = config.clone();
        changed.sources.reverse();
        assert!(!matches(Some(&changed)));
        changed = config.clone();
        changed.sources[1] = PathBuf::from("/srv/other");
        assert!(!matches(Some(&changed)));
        changed = config.clone();
        changed.allow_other = true;
        assert!(!matches(Some(&changed)));
        changed = config;
        changed.read_only = false;
        assert!(!matches(Some(&changed)));
    }

    #[test]
    fn managed_cleanup_removes_only_owned_resolved_config() {
        let mountpoint = tempfile::tempdir().expect("mountpoint tempdir");
        let runtime = tempfile::tempdir().expect("runtime tempdir");
        let original = tempfile::NamedTempFile::new().expect("user config");
        std::fs::write(original.path(), "user config unchanged").expect("user config bytes");
        let normalized = normalize_mountpoint(mountpoint.path());
        let paths = ManagedPaths {
            state: runtime.path().join("instance.state.json"),
            supervisor_pid: runtime.path().join("instance.supervisor.pid"),
            worker_pid: runtime.path().join("instance.worker.pid"),
            supervisor_log: runtime.path().join("instance.supervisor.log"),
            worker_log: runtime.path().join("instance.worker.log"),
            mount_config: runtime.path().join("instance.mount.toml"),
        };
        let mut state = sample_state("instance");
        state.mountpoint = normalized.to_string_lossy().to_string();
        state.mount_config = Some(ManagedMountConfig {
            packages: vec![],
            sources: vec![PathBuf::from("/srv/skills")],
            allow_other: false,
            read_only: false,
        });
        std::fs::write(&paths.mount_config, "owned frozen spec").expect("owned config");
        for mounts in [
            Ok(format!("skillfs {} fuse rw 0 0\n", normalized.display()).into_bytes()),
            Err(std::io::Error::new(
                std::io::ErrorKind::PermissionDenied,
                "unreadable mount table",
            )),
        ] {
            state.save(&paths.state).expect("mounted config state");
            std::fs::write(&paths.supervisor_pid, "supervisor pid fixture")
                .expect("supervisor pid");
            std::fs::write(&paths.worker_pid, "worker pid fixture").expect("worker pid");
            remove_instance_files(&paths, &normalized, mounts)
                .expect_err("busy or unknown mount must preserve config state");
            assert!(paths.mount_config.exists());
            assert!(paths.supervisor_pid.exists());
            assert!(paths.worker_pid.exists());
            let retained = ManagedState::load(&paths.state).expect("retained state");
            assert_eq!(retained.desired_state, DesiredState::Stopped);
            assert!(retained.mount_config.is_some());
        }
        for cleanup in 0..2 {
            std::fs::write(&paths.mount_config, "owned frozen spec").expect("owned config");
            match cleanup {
                0 => finish(&paths, &normalized),
                _ => teardown_instance(&paths, &normalized).expect("teardown"),
            }
            assert!(!paths.mount_config.exists());
            assert_eq!(
                std::fs::read_to_string(original.path()).expect("original config survives"),
                "user config unchanged"
            );
        }
    }

    fn assert_config_stop_retained_then_retry(
        unmount_result: Result<(), Box<dyn Error>>,
        mounts: impl FnOnce(&Path) -> std::io::Result<Vec<u8>>,
    ) {
        let runtime = tempfile::tempdir().expect("runtime tempdir");
        let original = tempfile::NamedTempFile::new().expect("user config");
        std::fs::write(original.path(), "user config unchanged").expect("user config bytes");
        let mountpoint = Path::new("/mnt/skillfs");
        let paths = ManagedPaths {
            state: runtime.path().join("instance.state.json"),
            supervisor_pid: runtime.path().join("instance.supervisor.pid"),
            worker_pid: runtime.path().join("instance.worker.pid"),
            supervisor_log: runtime.path().join("instance.supervisor.log"),
            worker_log: runtime.path().join("instance.worker.log"),
            mount_config: runtime.path().join("instance.mount.toml"),
        };
        let mut state = sample_state("instance");
        state.mount_config = Some(ManagedMountConfig {
            packages: vec![],
            sources: vec![PathBuf::from("/srv/skills")],
            allow_other: false,
            read_only: false,
        });
        state.save(&paths.state).expect("mounted config state");
        std::fs::write(&paths.mount_config, "owned frozen spec").expect("owned config");
        // Non-numeric fixtures exercise PID-file retention without signaling.
        std::fs::write(&paths.supervisor_pid, "supervisor pid fixture").expect("supervisor pid");
        std::fs::write(&paths.worker_pid, "worker pid fixture").expect("worker pid");

        teardown_instance_with_shutdown(
            &paths,
            mountpoint,
            |processes_gone| {
                assert!(processes_gone());
                assert_eq!(
                    ManagedState::load(&paths.state)
                        .expect("stopped before shutdown")
                        .desired_state,
                    DesiredState::Stopped
                );
                unmount_result
            },
            || mounts(mountpoint),
        )
        .expect_err("failed or unconfirmed unmount must retain managed state");

        let retained = ManagedState::load(&paths.state).expect("retained state");
        assert_eq!(retained.desired_state, DesiredState::Stopped);
        assert_eq!(retained.mount_config, state.mount_config);
        assert_eq!(retained.worker_args, state.worker_args);
        assert!(paths.supervisor_pid.exists());
        assert!(paths.worker_pid.exists());
        assert_eq!(
            std::fs::read_to_string(&paths.mount_config).expect("retained frozen config"),
            "owned frozen spec"
        );

        // Retry the same production teardown path against the retained record.
        teardown_instance_with_shutdown(
            &paths,
            mountpoint,
            |processes_gone| {
                assert!(processes_gone());
                Ok(())
            },
            || Ok(Vec::new()),
        )
        .expect("successful stop retry");
        assert!(!paths.state.exists());
        assert!(!paths.mount_config.exists());
        assert!(!paths.supervisor_pid.exists());
        assert!(!paths.worker_pid.exists());
        assert_eq!(
            std::fs::read_to_string(original.path()).expect("original config survives"),
            "user config unchanged"
        );
    }

    #[test]
    fn managed_stop_keeps_config_after_busy_unmount_and_retries() {
        // Even an absent final mount-table entry must not override failure.
        assert_config_stop_retained_then_retry(
            Err(std::io::Error::from_raw_os_error(libc::EBUSY).into()),
            |_| Ok(Vec::new()),
        );
    }

    #[test]
    fn managed_stop_keeps_config_when_mount_remains_and_retries() {
        assert_config_stop_retained_then_retry(Ok(()), |mountpoint| {
            Ok(format!("skillfs {} fuse rw 0 0\n", mountpoint.display()).into_bytes())
        });
    }

    #[test]
    fn managed_stop_keeps_config_when_mount_table_is_unreadable_and_retries() {
        assert_config_stop_retained_then_retry(Ok(()), |_| {
            Err(std::io::Error::new(
                std::io::ErrorKind::PermissionDenied,
                "unreadable mount table",
            ))
        });
    }

    // ---- signaling identity gate (#5065) ----

    #[test]
    fn pid_identity_requires_the_same_executable() {
        let me = std::process::id() as i32;
        let my_exe = std::env::current_exe().expect("current exe");
        assert!(
            pid_matches_program(me, &my_exe.to_string_lossy()),
            "a live process must match its own exe"
        );
        let other = tempfile::tempdir().expect("different executable directory");
        let basename = my_exe.file_name().expect("exe basename");
        let same_name = other.path().join(basename);
        std::fs::copy("/usr/bin/sleep", &same_name).expect("copy different executable");
        assert!(!pid_matches_program(me, &same_name.to_string_lossy()));
        assert!(
            !pid_matches_program(me, "/usr/bin/definitely-not-this-binary"),
            "a live unrelated program must not match the recorded skillfs path"
        );
    }

    struct StandIn(std::process::Child);

    impl StandIn {
        fn spawn(program: &Path) -> Self {
            let deadline = Instant::now() + Duration::from_secs(2);
            let child = loop {
                match std::process::Command::new(program).arg("30").spawn() {
                    Ok(child) => break child,
                    // Parallel forks can briefly inherit the copy's writable fd.
                    Err(error)
                        if error.raw_os_error() == Some(libc::ETXTBSY)
                            && Instant::now() < deadline =>
                    {
                        std::thread::sleep(Duration::from_millis(10));
                    }
                    Err(error) => panic!("spawn stand-in: {error}"),
                }
            };
            let stand_in = Self(child);
            wait_until_program_matches(stand_in.0.id() as i32, &program.to_string_lossy());
            stand_in
        }
    }

    impl Drop for StandIn {
        fn drop(&mut self) {
            let _ = self.0.kill();
            let _ = self.0.wait();
        }
    }

    #[test]
    fn pid_identity_accepts_hard_links_and_symlinks() {
        let dir = tempfile::tempdir().expect("executable directory");
        let program = dir.path().join("skillfs");
        let hard_link = dir.path().join("hard-link");
        let symlink = dir.path().join("symlink");
        std::fs::copy("/usr/bin/sleep", &program).expect("copy executable");
        std::fs::hard_link(&program, &hard_link).expect("hard link");
        std::os::unix::fs::symlink(&program, &symlink).expect("symlink");
        let child = StandIn::spawn(&hard_link);
        for path in [&program, &hard_link, &symlink] {
            assert!(pid_matches_program(
                child.0.id() as i32,
                &path.to_string_lossy()
            ));
        }
    }

    #[test]
    fn recorded_identity_survives_executable_deletion_and_replacement() {
        let dir = tempfile::tempdir().expect("executable directory");
        let program = dir.path().join("skillfs");
        std::fs::copy("/usr/bin/sleep", &program).expect("copy executable");
        let child = StandIn::spawn(&program);
        let pid = child.0.id() as i32;
        let mut state = sample_state("instance");
        state.worker_program = program.to_string_lossy().into_owned();
        state.worker_identity = Some(ExecutableIdentity::read(&program).expect("identity"));
        assert!(matches_program(pid, Some(&state)));

        std::fs::remove_file(&program).expect("unlink running executable");
        let exe = std::fs::read_link(format!("/proc/{pid}/exe")).expect("deleted executable");
        assert!(exe.as_os_str().as_encoded_bytes().ends_with(b" (deleted)"));
        assert!(matches_program(pid, Some(&state)));
        // Legacy state cannot prove identity once its executable is gone.
        assert!(!pid_matches_program(pid, &state.worker_program));

        std::fs::copy("/usr/bin/sleep", &program).expect("replace executable");
        let replacement = StandIn::spawn(&program);
        assert!(matches_program(pid, Some(&state)));
        assert!(!matches_program(replacement.0.id() as i32, Some(&state)));
    }

    #[test]
    fn teardown_spares_same_named_executables_in_both_pid_slots() {
        for legacy in [false, true] {
            for supervisor in [false, true] {
                let runtime = tempfile::tempdir().expect("runtime directory");
                let mountpoint = tempfile::tempdir().expect("mountpoint directory");
                let paths = ManagedPaths {
                    state: runtime.path().join("instance.state.json"),
                    supervisor_pid: runtime.path().join("instance.supervisor.pid"),
                    worker_pid: runtime.path().join("instance.worker.pid"),
                    supervisor_log: runtime.path().join("instance.supervisor.log"),
                    worker_log: runtime.path().join("instance.worker.log"),
                    mount_config: runtime.path().join("instance.mount.toml"),
                };
                let recorded = runtime.path().join("recorded/skillfs");
                let unrelated = runtime.path().join("unrelated/skillfs");
                std::fs::create_dir(recorded.parent().expect("recorded parent")).expect("mkdir");
                std::fs::create_dir(unrelated.parent().expect("unrelated parent")).expect("mkdir");
                std::fs::copy(std::env::current_exe().expect("test executable"), &recorded)
                    .expect("copy recorded executable");
                std::fs::copy("/usr/bin/sleep", &unrelated).expect("copy unrelated executable");
                let mut child = StandIn::spawn(&unrelated);
                let mut state = sample_state("instance");
                state.worker_program = recorded.to_string_lossy().into_owned();
                state.worker_identity = if legacy {
                    None
                } else {
                    Some(ExecutableIdentity::read(&recorded).expect("recorded identity"))
                };
                state.save(&paths.state).expect("save state");
                let pid_path = if supervisor {
                    &paths.supervisor_pid
                } else {
                    &paths.worker_pid
                };
                write_pid(pid_path, child.0.id()).expect("write recycled pid");
                teardown_instance_with_shutdown(
                    &paths,
                    mountpoint.path(),
                    |processes_gone| {
                        assert!(
                            processes_gone(),
                            "unrelated process must not delay shutdown"
                        );
                        // Keep the retry record even when a bystander PID exists.
                        Err("injected shutdown failure".into())
                    },
                    || Ok(Vec::new()),
                )
                .expect_err("injected shutdown failure is surfaced");
                assert!(child.0.try_wait().expect("child status").is_none());
                assert!(paths.state.exists());
                assert!(pid_path.exists());
            }
        }
    }

    /// A pid that cannot be resolved (dead, or not ours) is a mismatch:
    /// the gate fails spare, never fails kill.
    #[test]
    fn pid_identity_of_unresolvable_pid_is_false() {
        // Spawn and reap a child so its pid is guaranteed dead afterwards.
        let mut child = std::process::Command::new("true")
            .spawn()
            .expect("spawn true");
        let pid = child.id() as i32;
        child.wait().expect("reap child");
        assert!(!pid_alive(pid), "reaped pid must be dead");
        assert!(!pid_matches_program(pid, "/usr/bin/skillfs"));
        let mut state = sample_state("instance");
        state.worker_identity = Some(ExecutableIdentity::read("/proc/self/exe").expect("identity"));
        assert!(!matches_program(pid, Some(&state)));
    }

    /// The recorded program from state gates teardown signaling: a live
    /// child that is NOT the recorded program must survive `stop` —
    /// including SIGTERM — while cleanup
    /// proceeds as if the pid were gone. Regression for #5065: a stale
    /// managed pid file must not kill a recycled-pid process.
    #[test]
    fn teardown_spares_a_recycled_pid_of_another_program() {
        let runtime = tempfile::tempdir().expect("runtime tempdir");
        let mountpoint = tempfile::tempdir().expect("mountpoint tempdir");
        let paths = ManagedPaths {
            state: runtime.path().join("instance.state.json"),
            supervisor_pid: runtime.path().join("instance.supervisor.pid"),
            worker_pid: runtime.path().join("instance.worker.pid"),
            supervisor_log: runtime.path().join("instance.supervisor.log"),
            worker_log: runtime.path().join("instance.worker.log"),
            mount_config: runtime.path().join("instance.mount.toml"),
        };
        let mut state = sample_state("instance");
        // The recorded program is skillfs; the recycled pid runs something
        // else entirely.
        state.worker_program = "/usr/bin/skillfs".to_string();
        state.save(&paths.state).expect("save state");

        let mut child = std::process::Command::new("sleep")
            .arg("30")
            .spawn()
            .expect("spawn recycled-pid stand-in");
        let pid = child.id() as i32;
        std::fs::write(&paths.worker_pid, pid.to_string()).expect("write worker pid");

        // Shutdown reports the processes gone immediately (the gate says so)
        // and the mount table is empty, so teardown goes straight to
        // file cleanup without waiting the full shutdown timeout.
        teardown_instance_with_shutdown(
            &paths,
            mountpoint.path(),
            |processes_gone| {
                // The unrelated process is alive, but the identity gate must
                // already report it as gone.
                assert!(
                    processes_gone(),
                    "an identity-mismatched pid must be treated as gone"
                );
                Ok(())
            },
            || Ok(Vec::new()),
        )
        .expect("teardown succeeds without signaling");

        // The child must still be running: no SIGTERM, no SIGKILL.
        std::thread::sleep(Duration::from_millis(150));
        assert!(
            child.try_wait().expect("try_wait").is_none(),
            "an unrelated process reusing a managed pid must not be signaled"
        );
        child.kill().expect("cleanup child");
        child.wait().expect("reap child");
    }

    /// The matching-program case keeps working end to end: a real child of
    /// the recorded program (here, the test binary itself playing the
    /// worker) is signaled, and the shutdown hook observes it gone only
    /// after it exits.
    #[test]
    fn teardown_signals_a_matching_program() {
        let runtime = tempfile::tempdir().expect("runtime tempdir");
        let mountpoint = tempfile::tempdir().expect("mountpoint tempdir");
        let paths = ManagedPaths {
            state: runtime.path().join("instance.state.json"),
            supervisor_pid: runtime.path().join("instance.supervisor.pid"),
            worker_pid: runtime.path().join("instance.worker.pid"),
            supervisor_log: runtime.path().join("instance.supervisor.log"),
            worker_log: runtime.path().join("instance.worker.log"),
            mount_config: runtime.path().join("instance.mount.toml"),
        };
        let mut state = sample_state("instance");
        // Record a real binary the child runs, so /proc/<pid>/exe matches.
        // `sleep` is used instead of the test binary's --help: the role must
        // stay alive under the default TERM disposition so the test can
        // observe that teardown's TERM was actually delivered (exit status
        // = signal SIGTERM), not merely that the process disappeared.
        state.worker_program = "/usr/bin/sleep".to_string();
        state.worker_identity =
            Some(ExecutableIdentity::read(&state.worker_program).expect("worker identity"));
        state.save(&paths.state).expect("save state");

        let mut child = std::process::Command::new("sleep")
            .arg("30")
            .stdout(std::process::Stdio::null())
            .stderr(std::process::Stdio::null())
            .spawn()
            .expect("spawn matching stand-in");
        let pid = child.id() as i32;
        std::fs::write(&paths.worker_pid, pid.to_string()).expect("write worker pid");
        // Readiness handshake: wait until /proc/<pid>/exe matches the
        // recorded program, so the identity check never races the
        // execve from the test executable into the stand-in.
        wait_until_program_matches(pid, &state.worker_program);

        teardown_instance_with_shutdown(
            &paths,
            mountpoint.path(),
            |processes_gone| {
                // The hook runs after teardown's SIGTERM, so the child's exit
                // races this probe: between the SIGTERM and the hook, the
                // child may have died into its zombie state, where
                // `/proc/<pid>/exe` is already unreadable and `processes_gone()`
                // reports true while `try_wait` has not yet observed the exit.
                // Neither a liveness assertion nor a nonblocking probe can
                // close that window; a blocking reap can. The hook therefore
                // blocks (bounded by a generous multiple of the signal's
                // delivery time) until the child is reaped, then asserts the
                // delivered signal — and after the reap, `processes_gone()`
                // is deterministically true, so that contract holds too.
                let deadline = Instant::now() + Duration::from_secs(10);
                let status = loop {
                    match child.try_wait() {
                        Ok(Some(status)) => break status,
                        // `try_wait` errors are transient (waitpid EINTR on
                        // signal-heavy scheduling); keep retrying until the
                        // deadline, like the still-running arm.
                        Ok(None) => {}
                        Err(e) if e.kind() == std::io::ErrorKind::Interrupted => {}
                        Err(e) => {
                            let _ = child.kill();
                            let _ = child.wait();
                            panic!("reaping probe failed: {e}");
                        }
                    }
                    if Instant::now() >= deadline {
                        let _ = child.kill();
                        let _ = child.wait();
                        panic!("child reaping probe timed out before the SIGTERM took effect");
                    }
                    std::thread::sleep(Duration::from_millis(5));
                };
                assert_eq!(
                    status.signal(),
                    Some(libc::SIGTERM),
                    "the reaped child must show teardown's SIGTERM, got {status}"
                );
                assert!(
                    processes_gone(),
                    "after the reap the identity-matched pid must count as gone"
                );
                Ok(())
            },
            || Ok(Vec::new()),
        )
        .expect("teardown succeeds");
        assert!(!paths.worker_pid.exists(), "pid file cleaned up");

        // The hook above already reaped the child via `try_wait`, so this
        // `wait` returns the same cached status; it re-asserts the delivered
        // signal outside the hook, where a failure cannot mask the teardown
        // result itself.
        let status = child.wait().expect("reap matching child");
        assert_eq!(
            status.signal(),
            Some(libc::SIGTERM),
            "the matching worker must die from teardown's SIGTERM, got {status}"
        );
    }

    /// An identity-mismatched supervisor pid must count as *absent* for the
    /// worker fallback: the orphan worker still receives its graceful TERM
    /// (instead of waiting out the timeout for a SIGKILL that bypasses its
    /// cleanup), while the unrelated process sitting on the supervisor pid
    /// is spared entirely.
    #[test]
    fn worker_fallback_fires_when_supervisor_pid_is_recycled() {
        let runtime = tempfile::tempdir().expect("runtime tempdir");
        let mountpoint = tempfile::tempdir().expect("mountpoint tempdir");
        let paths = ManagedPaths {
            state: runtime.path().join("instance.state.json"),
            supervisor_pid: runtime.path().join("instance.supervisor.pid"),
            worker_pid: runtime.path().join("instance.worker.pid"),
            supervisor_log: runtime.path().join("instance.supervisor.log"),
            worker_log: runtime.path().join("instance.worker.log"),
            mount_config: runtime.path().join("instance.mount.toml"),
        };
        let mut state = sample_state("instance");
        state.worker_program = "/usr/bin/sleep".to_string();
        state.save(&paths.state).expect("save state");

        // The worker: a genuine stand-in of the recorded program.
        let mut worker = std::process::Command::new("sleep")
            .arg("30")
            .stdout(std::process::Stdio::null())
            .stderr(std::process::Stdio::null())
            .spawn()
            .expect("spawn worker stand-in");
        let worker_pid = worker.id() as i32;
        std::fs::write(&paths.worker_pid, worker_pid.to_string()).expect("write worker pid");
        wait_until_program_matches(worker_pid, &state.worker_program);

        // The supervisor slot: an unrelated long-lived process of a
        // different program (`sh` vs the recorded `sleep`; two commands
        // keep sh from exec-ing the single sleep).
        let mut bystander = std::process::Command::new("sh")
            .arg("-c")
            .arg("sleep 30; sleep 30")
            .stdout(std::process::Stdio::null())
            .stderr(std::process::Stdio::null())
            .spawn()
            .expect("spawn supervisor stand-in");
        let bystander_pid = bystander.id() as i32;
        std::fs::write(&paths.supervisor_pid, bystander_pid.to_string())
            .expect("write supervisor pid");

        teardown_instance_with_shutdown(
            &paths,
            mountpoint.path(),
            |_processes_gone| Ok(()),
            || Ok(Vec::new()),
        )
        .expect("teardown succeeds");

        // The worker must have received TERM (die by signal 15), not the
        // timeout's KILL — the fallback fired despite the recycled
        // supervisor pid.
        let status = worker.wait().expect("reap worker");
        assert_eq!(
            status.signal(),
            Some(libc::SIGTERM),
            "the orphan worker must get graceful SIGTERM, got {status}"
        );

        // The bystander must have survived both TERM and KILL; reap it.
        std::thread::sleep(Duration::from_millis(150));
        assert!(
            bystander.try_wait().expect("try_wait").is_none(),
            "an unrelated process in the supervisor slot must not be signaled"
        );
        bystander.kill().expect("cleanup bystander");
        bystander.wait().expect("reap bystander");
    }

    /// An unreadable state file leaves no recorded program: direct
    /// signaling is disabled entirely (fail spare) and the live pid of an
    /// unknown program is spared.
    #[test]
    fn teardown_without_readable_state_signals_nothing() {
        let runtime = tempfile::tempdir().expect("runtime tempdir");
        let mountpoint = tempfile::tempdir().expect("mountpoint tempdir");
        let paths = ManagedPaths {
            state: runtime.path().join("instance.state.json"),
            supervisor_pid: runtime.path().join("instance.supervisor.pid"),
            worker_pid: runtime.path().join("instance.worker.pid"),
            supervisor_log: runtime.path().join("instance.supervisor.log"),
            worker_log: runtime.path().join("instance.worker.log"),
            mount_config: runtime.path().join("instance.mount.toml"),
        };
        // No state file at all.

        let mut child = std::process::Command::new("sleep")
            .arg("30")
            .spawn()
            .expect("spawn stand-in");
        let pid = child.id() as i32;
        std::fs::write(&paths.worker_pid, pid.to_string()).expect("write worker pid");

        teardown_instance_with_shutdown(
            &paths,
            mountpoint.path(),
            |processes_gone| {
                assert!(
                    processes_gone(),
                    "an unverifiable pid must be treated as gone for signaling"
                );
                Ok(())
            },
            || Ok(Vec::new()),
        )
        .expect("teardown succeeds");

        std::thread::sleep(Duration::from_millis(150));
        assert!(
            child.try_wait().expect("try_wait").is_none(),
            "without a readable state the recorded pid must not be signaled"
        );
        child.kill().expect("cleanup child");
        child.wait().expect("reap child");
    }

    #[cfg(unix)]
    #[test]
    fn save_does_not_publish_through_a_planted_staging_entry() {
        // A fixed staging path makes any entry already sitting there the
        // publication vehicle: writing through a symlink would clobber its
        // target and rename the link itself onto the state path. Plant
        // entries at the legacy fixed name and at the first candidates of a
        // private counter (injected via `save_with_counter`), so the save
        // deterministically hits every planted name — parallel tests can no
        // longer advance the sequence between the plant and the save and
        // leave the collision unexercised.
        let dir = tempfile::tempdir().unwrap();
        let state_path = dir.path().join("mnt-0000dead.state.json");
        let victim = dir.path().join("victim.txt");
        std::fs::write(&victim, "untouched").unwrap();
        // Legacy fixed staging name (`with_extension("json.tmp")`).
        std::os::unix::fs::symlink(&victim, state_path.with_extension("json.tmp")).unwrap();
        let counter = AtomicU64::new(0);
        // The first two candidates this save must refuse and skip.
        let planted: Vec<PathBuf> = (0..2)
            .map(|seq| {
                dir.path().join(format!(
                    ".mnt-0000dead.state.json.{}.{}.tmp",
                    std::process::id(),
                    seq
                ))
            })
            .collect();
        for candidate in &planted {
            std::os::unix::fs::symlink(&victim, candidate).unwrap();
        }

        sample_state("mnt-0000dead")
            .save_with_counter(&state_path, &counter)
            .unwrap();

        // The save really collided with both planted candidates: a private
        // counter starting at 0 makes the save consume 0, 1 (refused) and
        // then 2 (created), and exactly that.
        assert_eq!(
            counter.load(Ordering::Relaxed),
            3,
            "the save must have refused both planted candidates and \
             published on the third name"
        );
        // The skipped entries are still the planted symlinks, untouched.
        for candidate in &planted {
            assert!(
                std::fs::symlink_metadata(candidate)
                    .unwrap()
                    .file_type()
                    .is_symlink(),
                "a refused candidate must be left as-is, not removed: {candidate:?}"
            );
        }
        assert!(
            !std::fs::symlink_metadata(&state_path)
                .unwrap()
                .file_type()
                .is_symlink(),
            "the published state must be a regular file"
        );
        assert_eq!(
            std::fs::read_to_string(&victim).unwrap(),
            "untouched",
            "no planted staging entry may be written through"
        );
        let loaded = ManagedState::load(&state_path).unwrap();
        assert_eq!(loaded.instance_id, "mnt-0000dead");
        assert_eq!(loaded.desired_state, DesiredState::Mounted);
    }

    #[test]
    fn concurrent_saves_in_one_process_all_publish() {
        // Every save must own its staging path. With one path shared by all
        // saves in the process, concurrent callers truncate each other's
        // staging bytes and the last rename can publish a torn file.
        let dir = tempfile::tempdir().unwrap();
        let state_path = dir.path().join("mnt-0000beef.state.json");
        let barrier = std::sync::Arc::new(std::sync::Barrier::new(8));
        let handles: Vec<_> = (0..8)
            .map(|worker| {
                let state_path = state_path.clone();
                let barrier = std::sync::Arc::clone(&barrier);
                std::thread::spawn(move || {
                    let mut state = sample_state("mnt-0000beef");
                    state.mountpoint = format!("/mnt/skillfs-{worker}");
                    barrier.wait();
                    (0..40).filter(|_| state.save(&state_path).is_ok()).count()
                })
            })
            .collect();
        let published: usize = handles
            .into_iter()
            .map(|handle| handle.join().unwrap())
            .sum();
        assert_eq!(published, 320, "every concurrent save must publish");
        // Whichever save won, the published state is complete, never torn.
        let loaded = ManagedState::load(&state_path).unwrap();
        assert_eq!(loaded.instance_id, "mnt-0000beef");
        assert_eq!(loaded.desired_state, DesiredState::Mounted);
    }

    #[test]
    fn save_leaves_a_foreign_staging_entry_alone() {
        // Only the call that created a staging file may remove it: an entry
        // left by a crashed save (or a concurrent writer) must survive a
        // failing save's cleanup. The entry is planted at the first
        // candidate of a private counter (injected via `save_with_counter`),
        // so this save deterministically collides with it regardless of
        // parallel tests advancing the process-global sequence.
        let dir = tempfile::tempdir().unwrap();
        let state_path = dir.path().join("mnt-0000cafe.state.json");
        let counter = AtomicU64::new(0);
        let foreign = dir.path().join(format!(
            ".mnt-0000cafe.state.json.{}.0.tmp",
            std::process::id()
        ));
        std::fs::write(&foreign, "foreign leftover").unwrap();

        sample_state("mnt-0000cafe")
            .save_with_counter(&state_path, &counter)
            .unwrap();

        // The save collided with the foreign entry (candidate 0 refused)
        // and published on the next name — exactly two counter draws.
        assert_eq!(
            counter.load(Ordering::Relaxed),
            2,
            "the save must have refused the foreign candidate and \
             published on the next name"
        );
        assert_eq!(
            std::fs::read_to_string(&foreign).unwrap(),
            "foreign leftover",
            "a foreign staging entry must be left alone"
        );
        assert!(ManagedState::load(&state_path).is_ok());
    }

    #[test]
    fn current_desired_state_missing_file_is_stopped() {
        let dir = tempfile::tempdir().unwrap();
        let missing = dir.path().join("nope.json");
        assert_eq!(current_desired_state(&missing), DesiredState::Stopped);
    }

    #[test]
    fn classify_mount_absent_path_is_not_mounted() {
        let dir = tempfile::tempdir().unwrap();
        let never_mounted = dir.path().join("not-a-mount");
        assert_eq!(classify_mount(&never_mounted), MountState::NotMounted);
    }

    #[test]
    fn classify_mount_plain_dir_is_not_mounted() {
        // A real, accessible directory that is not a mountpoint classifies as
        // NotMounted (it is not present in /proc/mounts), never Ready.
        let dir = tempfile::tempdir().unwrap();
        assert_eq!(classify_mount(dir.path()), MountState::NotMounted);
    }

    #[test]
    fn is_mount_ready_false_for_plain_dir() {
        let dir = tempfile::tempdir().unwrap();
        assert!(!is_mount_ready(dir.path()));
    }

    #[test]
    fn clear_mount_is_ok_when_nothing_mounted() {
        let dir = tempfile::tempdir().unwrap();
        // Not a mountpoint, so clear_mount must succeed immediately without
        // invoking any unmount tooling.
        clear_mount(dir.path(), None).unwrap();
    }

    #[test]
    fn secure_dir_creates_private_directory() {
        use std::os::unix::fs::PermissionsExt;
        let parent = tempfile::tempdir().unwrap();
        let dir = parent.path().join("skillfs");
        secure_dir(&dir).unwrap();
        assert!(dir.is_dir());
        let mode = std::fs::metadata(&dir).unwrap().permissions().mode() & 0o777;
        assert_eq!(
            mode, 0o700,
            "runtime dir must be created 0700, got {mode:o}"
        );
    }

    #[test]
    fn secure_dir_tightens_loose_permissions() {
        use std::os::unix::fs::PermissionsExt;
        let parent = tempfile::tempdir().unwrap();
        let dir = parent.path().join("skillfs");
        std::fs::create_dir(&dir).unwrap();
        std::fs::set_permissions(&dir, std::fs::Permissions::from_mode(0o755)).unwrap();
        secure_dir(&dir).unwrap();
        let mode = std::fs::metadata(&dir).unwrap().permissions().mode() & 0o777;
        assert_eq!(mode & 0o077, 0, "group/other bits must be stripped");
    }

    #[test]
    fn secure_dir_rejects_symlink() {
        let parent = tempfile::tempdir().unwrap();
        let target = parent.path().join("real");
        std::fs::create_dir(&target).unwrap();
        let link = parent.path().join("skillfs");
        std::os::unix::fs::symlink(&target, &link).unwrap();
        let err = secure_dir(&link).unwrap_err();
        assert!(
            err.to_string().contains("symlink"),
            "expected symlink rejection, got: {err}"
        );
    }

    #[test]
    fn active_instance_matches_only_the_recorded_source_and_mountpoint() {
        let state = ManagedState {
            schema_version: STATE_SCHEMA_VERSION,
            instance_id: "abc".to_string(),
            mountpoint: "/mnt/skills".to_string(),
            source: "/srv/src-a".to_string(),
            mount_config: None,
            fsname: None,
            worker_program: "/usr/bin/skillfs".to_string(),
            worker_identity: None,
            worker_args: vec![],
            desired_state: DesiredState::Mounted,
        };
        let mnt = Path::new("/mnt/skills");
        assert!(active_instance_matches(
            &state,
            Path::new("/srv/src-a"),
            mnt,
            None
        ));
        // Same mountpoint, different source: the instance id collides, so the
        // request must be refused rather than reported as already active.
        assert!(!active_instance_matches(
            &state,
            Path::new("/srv/src-b"),
            mnt,
            None
        ));
        assert!(!active_instance_matches(
            &state,
            Path::new("/srv/src-a"),
            Path::new("/mnt/other"),
            None
        ));
    }

    #[test]
    fn runtime_dir_prefers_xdg_runtime_dir() {
        // Safe: single-threaded unit test process; we restore afterward.
        let prev = std::env::var_os("XDG_RUNTIME_DIR");
        unsafe {
            std::env::set_var("XDG_RUNTIME_DIR", "/run/user/12345");
        }
        assert_eq!(runtime_dir(), PathBuf::from("/run/user/12345/skillfs"));
        unsafe {
            match prev {
                Some(v) => std::env::set_var("XDG_RUNTIME_DIR", v),
                None => std::env::remove_var("XDG_RUNTIME_DIR"),
            }
        }
    }
}
