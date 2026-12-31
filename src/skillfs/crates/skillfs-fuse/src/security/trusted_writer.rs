//! Trusted ledger writer process gate.
//!
//! Ordinary mount-path callers must remain unable to mutate
//! `.skill-meta/**`; that is the S1 default and the security
//! invariant. At the same time the configured ledger provider needs
//! a way to write manifests, scan results, and version snapshots into
//! `.skill-meta/**` from outside the agent sandbox. The two
//! requirements conflict unless SkillFS can identify the ledger writer
//! at the FUSE-callback boundary.
//!
//! ## Identity modes
//!
//! **Production (recommended): `--trusted-writer-exe <PATH>`**
//!
//! Matches the FUSE caller's executable via `/proc/<tgid>/exe`.
//! The configured path is canonicalized at startup and its on-disk
//! file identity `(dev, ino)` is pinned. Each request compares the
//! resolved exe path and the running image's `(dev, ino)` — obtained
//! by statting `/proc/<tgid>/exe` directly rather than the resolved
//! path string, to prevent mount-namespace bind-mount spoofing and
//! path-replacement TOCTOU — against the pinned values, plus
//! starttime bracketing for PID reuse defense. This is resistant to
//! `prctl(PR_SET_NAME)` spoofing and same-basename binary
//! substitution.
//!
//! **Compatibility (deprecated): `--trusted-writer <NAME>`**
//!
//! Matches the FUSE caller's process `comm` (via
//! `/proc/<tgid>/comm`). Process `comm` is spoofable by any local
//! process via `prctl(PR_SET_NAME)` or by exec'ing a binary whose
//! basename matches. This mode is retained for backward
//! compatibility only and should not be used in production.
//!
//! When both are configured, exe identity is the sole authorization
//! basis; comm is logged for context but does not influence the
//! allow/deny decision.
//!
//! ## Scope
//!
//! This module ships an operator-configured identity gate with
//! starttime verification, scoped strictly to `.skill-meta/**`
//! mutation. It is intentionally narrow:
//!
//! * Default disabled. Without a configured trusted writer name the
//!   gate denies everyone, matching the pre-existing
//!   [`super::policy::SkillMetaProtectionPolicy`] behavior bit-for-bit.
//! * Linux-only identity resolution. The FUSE-supplied `pid` is
//!   actually a kernel-side TID; the resolver dereferences it through
//!   `/proc/<pid>/status` to its `Tgid`, then reads
//!   `/proc/<tgid>/comm`. Single-threaded ledger invocations have
//!   `TID == TGID` so the extra hop is a no-op for the common path; for
//!   multi-threaded callers it pins identity to the binary's comm
//!   rather than the per-thread name a worker might be carrying.
//!   Non-Linux targets always resolve to `None`, which the policy
//!   treats as deny-by-default.
//! * The bypass applies only to `.skill-meta/**` mutation that
//!   [`super::policy::SkillMetaProtectionPolicy`] would otherwise deny.
//!   It does **not** touch lifecycle reserved roots, the `skill-discover`
//!   virtual namespace, virtual paths, cross-skill policy, xattr policy,
//!   symlink/link/FIFO policy, or any non-`.skill-meta` write surface.
//! * The bypass is observable. SkillFS emits an audit
//!   [`super::event::SkillEventKind::PolicyDecision`] (allowed) record
//!   with `trusted_writer=<name>` folded into the existing `detail`
//!   string so the JSONL audit shape stays unchanged.
//!
//! Known limitations (deliberate, documented for the security review):
//!
//! * **Compatibility comm gate** (`--trusted-writer`): process `comm`
//!   can be spoofed via `prctl(PR_SET_NAME)` or same-basename exec.
//!   Not a production identity.
//! * **Exe identity** (`--trusted-writer-exe`): pins the on-disk
//!   binary via `(dev, ino)`. A replaced binary (different inode) is
//!   rejected, but an in-place overwrite to the same inode is not
//!   detected by the file identity alone. Still not remote
//!   attestation.
//! * Root / `sudo` invocation does **not** bypass the gate
//!   automatically. The configured identity still has to match.
//! * If the FUSE request's pid cannot be resolved (kernel races,
//!   `/proc` not mounted, pid namespace mismatch), the gate denies —
//!   there is no open-on-fail relaxation.
//! * Linux is the only supported `proc` substrate. Other Unix targets
//!   compile cleanly but always deny.
//!
//! Future hardening directions:
//!
//! * Move ledger writes off the FUSE mount path entirely and onto a
//!   dedicated daemon socket authenticated via `SO_PEERCRED` /
//!   `SCM_CREDENTIALS`.

use std::collections::HashMap;
use std::path::{Path, PathBuf};
use std::sync::Arc;

use parking_lot::Mutex;

/// Operator-supplied process-name gate for `.skill-meta/**` mutation.
///
/// Default constructed via [`TrustedWriterConfig::disabled`] (or
/// [`Default::default`]). [`TrustedWriterConfig::with_process_name`] is
/// the only way to enable it.
///
/// `expected_process_name` is compared byte-for-byte against the value
/// resolved by the configured [`ProcessIdentityResolver`]. The Linux
/// resolver follows the FUSE caller TID to its TGID, then returns
/// `/proc/<tgid>/comm` minus its trailing newline, which is at most
/// 15 bytes — operators should configure an identity within that limit.
///
/// When starttime is available, the gate caches `(pid, starttime)` on
/// first match and denies subsequent requests from the same pid if the
/// starttime changed (PID reuse defense).
#[derive(Debug, Default)]
pub struct TrustedWriterConfig {
    /// Compatibility / deprecated process-name identity.
    expected_process_name: Option<String>,
    /// Production executable identity: canonical path.
    expected_exe_path: Option<PathBuf>,
    /// Production executable identity: `(dev, ino)` from startup stat.
    expected_exe_file_id: Option<FileId>,
    pinned: Mutex<HashMap<u32, u64>>,
}

impl TrustedWriterConfig {
    pub fn disabled() -> Self {
        Self {
            expected_process_name: None,
            expected_exe_path: None,
            expected_exe_file_id: None,
            pinned: Mutex::new(HashMap::new()),
        }
    }

    /// Compatibility gate: match by process `comm` only.
    /// Empty strings are treated as disabled.
    pub fn with_process_name(name: impl Into<String>) -> Self {
        let name = name.into();
        if name.trim().is_empty() {
            return Self::disabled();
        }
        Self {
            expected_process_name: Some(name),
            expected_exe_path: None,
            expected_exe_file_id: None,
            pinned: Mutex::new(HashMap::new()),
        }
    }

    /// Production gate: match by executable file identity.
    pub fn with_executable(path: PathBuf, file_id: FileId) -> Self {
        Self {
            expected_process_name: None,
            expected_exe_path: Some(path),
            expected_exe_file_id: Some(file_id),
            pinned: Mutex::new(HashMap::new()),
        }
    }

    /// Production gate with compatibility comm context (for logging).
    /// The exe identity is the authorization basis; comm is log-only.
    pub fn with_executable_and_compat_name(
        path: PathBuf,
        file_id: FileId,
        name: impl Into<String>,
    ) -> Self {
        let name = name.into();
        Self {
            expected_process_name: if name.trim().is_empty() {
                None
            } else {
                Some(name)
            },
            expected_exe_path: Some(path),
            expected_exe_file_id: Some(file_id),
            pinned: Mutex::new(HashMap::new()),
        }
    }

    pub fn is_enabled(&self) -> bool {
        self.expected_process_name.is_some() || self.expected_exe_path.is_some()
    }

    pub fn is_exe_enabled(&self) -> bool {
        self.expected_exe_path.is_some()
    }

    pub fn expected_process_name(&self) -> Option<&str> {
        self.expected_process_name.as_deref()
    }

    pub fn expected_exe_path(&self) -> Option<&Path> {
        self.expected_exe_path.as_deref()
    }

    pub fn expected_exe_file_id(&self) -> Option<FileId> {
        self.expected_exe_file_id
    }
}

/// On-disk file identity: `(dev, ino)` from `stat`. Used to pin a
/// specific executable binary so the gate survives path renames.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash)]
pub struct FileId {
    pub dev: u64,
    pub ino: u64,
}

impl std::fmt::Display for FileId {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        write!(f, "dev={},ino={}", self.dev, self.ino)
    }
}

/// Resolved process identity for the trusted-writer gate.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ProcessIdentity {
    pub comm: String,
    pub starttime: Option<u64>,
    pub exe_path: Option<PathBuf>,
    pub exe_file_id: Option<FileId>,
}

/// Indirection between the FUSE callback layer and the host's pid →
/// process identity lookup so the policy is unit-testable without
/// spawning real processes.
///
/// Implementations must be cheap, non-blocking, and side-effect free
/// — they run on the FUSE thread.
pub trait ProcessIdentityResolver: Send + Sync + 'static {
    /// Best-effort lookup. Returns `None` when the identity cannot be
    /// determined. The policy treats `None` as deny.
    fn resolve_identity(&self, pid: u32) -> Option<ProcessIdentity>;

    /// Convenience wrapper returning just the comm name.
    fn resolve_process_name(&self, pid: u32) -> Option<String> {
        self.resolve_identity(pid).map(|id| id.comm)
    }
}

/// Linux resolver based on `/proc/<tgid>/comm`.
///
/// FUSE callbacks pass the kernel-side `pid` of the requesting task,
/// which on Linux is a per-thread TID rather than a process group
/// identifier. The gate cares about *process* identity — a
/// per-thread comm can be set independently via
/// `pthread_setname_np`, so reading the TID's comm is both noisy
/// (cargo test renames worker threads, tokio worker threads carry
/// `tokio-runtime-w*`) and weaker as an identity signal. The
/// resolver therefore first dereferences `pid` to its `Tgid` via
/// `/proc/<pid>/status`, then reads `/proc/<tgid>/comm`. Single-
/// threaded ledger invocations have `TID == TGID == PID`, so the
/// extra step is a no-op for the common path.
///
/// The returned string is the comm file's contents with any trailing
/// newline stripped. On non-Linux targets the resolver compiles
/// cleanly but always returns `None`, which the gate treats as
/// deny-by-default.
#[derive(Debug, Default, Clone, Copy)]
pub struct LinuxProcCommResolver;

impl LinuxProcCommResolver {
    pub fn new() -> Self {
        Self
    }

    /// `/proc/<tgid>/comm` path on Linux. Exposed as a helper so
    /// tests can pin the path shape without depending on a live
    /// `/proc`.
    #[cfg(target_os = "linux")]
    pub fn comm_path(tgid: u32) -> PathBuf {
        PathBuf::from(format!("/proc/{tgid}/comm"))
    }

    /// `/proc/<pid>/status` path on Linux. Exposed as a helper so
    /// tests can pin the path shape and the parser can be unit-tested
    /// without `/proc`.
    #[cfg(target_os = "linux")]
    pub fn status_path(pid: u32) -> PathBuf {
        PathBuf::from(format!("/proc/{pid}/status"))
    }
}

impl LinuxProcCommResolver {
    #[cfg(target_os = "linux")]
    pub fn stat_path(tgid: u32) -> PathBuf {
        PathBuf::from(format!("/proc/{tgid}/stat"))
    }

    #[cfg(target_os = "linux")]
    pub fn exe_symlink_path(tgid: u32) -> PathBuf {
        PathBuf::from(format!("/proc/{tgid}/exe"))
    }
}

/// Resolve executable display path and running-image `(dev, ino)` directly
/// from a `/proc/<tgid>/exe`-shaped symlink.
///
/// The display path comes from `read_link`, while the file identity comes from
/// statting `exe_link` itself (following the kernel procfs magic link directly
/// to the running executable's inode) rather than statting the resolved path
/// string in SkillFS's own mount namespace. Statting the path string allows an
/// unprivileged caller in a private mount namespace (`unshare -Ur -m`) to
/// bind-mount an attacker binary over the configured trusted executable path
/// and trick SkillFS into statting the host's legitimate binary instead of the
/// running image, and also opens a TOCTOU race against path replacement.
#[cfg(target_os = "linux")]
fn resolve_exe_from_link(exe_link: &Path) -> Option<(PathBuf, FileId)> {
    use std::os::unix::fs::MetadataExt;

    let exe_path = std::fs::read_link(exe_link).ok()?;
    // Follow the procfs symlink directly to the running executable inode,
    // never the resolved path string in our own mount namespace.
    let meta = std::fs::metadata(exe_link).ok()?;
    Some((
        exe_path,
        FileId {
            dev: meta.dev(),
            ino: meta.ino(),
        },
    ))
}

impl ProcessIdentityResolver for LinuxProcCommResolver {
    #[cfg(target_os = "linux")]
    fn resolve_identity(&self, pid: u32) -> Option<ProcessIdentity> {
        let tgid = read_tgid_from_status(&Self::status_path(pid))?;
        let stat_path = Self::stat_path(tgid);
        let starttime_before = read_starttime_from_stat(&stat_path);
        // comm is log-only in exe mode, and in comm mode an empty string
        // can never equal a configured name. A raw-byte comm (non-UTF-8
        // executable name, or a UTF-8 name the kernel truncated to 15
        // bytes mid-character) must not fail the whole identity lookup.
        let comm = read_comm_file(&Self::comm_path(tgid)).unwrap_or_default();
        let (exe_path, exe_file_id) = match resolve_exe_from_link(&Self::exe_symlink_path(tgid)) {
            Some((path, file_id)) => (Some(path), Some(file_id)),
            None => (None, None),
        };
        let starttime_after = read_starttime_from_stat(&stat_path);
        // Bracket `/proc/<tgid>/exe` collection with starttime reads so a PID
        // reused mid-lookup fails closed instead of mixing attributes across
        // two different processes.
        if starttime_before != starttime_after {
            return None;
        }
        Some(ProcessIdentity {
            comm,
            starttime: starttime_before,
            exe_path,
            exe_file_id,
        })
    }

    #[cfg(not(target_os = "linux"))]
    fn resolve_identity(&self, _pid: u32) -> Option<ProcessIdentity> {
        None
    }
}

/// Parse a `Tgid:` line out of a `/proc/<pid>/status`-shaped file and
/// return the TGID it advertises. `None` on missing file, missing
/// line, malformed integer, or empty file.
///
/// The `Name:` line of the same file can carry raw (non-UTF-8) bytes,
/// so the contents are decoded lossily: the parsed `Tgid:` field is
/// ASCII and unaffected.
///
/// Public so tests can drive the parser against a temporary file
/// without involving `/proc`.
pub fn read_tgid_from_status(path: &Path) -> Option<u32> {
    let bytes = std::fs::read(path).ok()?;
    let text = String::from_utf8_lossy(&bytes);
    parse_tgid_from_status_text(&text)
}

/// Pure parser for a `/proc/<pid>/status`-shaped string.
///
/// Splits the input by newlines, finds the line starting with
/// `Tgid:`, and parses the second whitespace-separated token as a
/// `u32`.
fn parse_tgid_from_status_text(text: &str) -> Option<u32> {
    let line = text.lines().find(|l| l.starts_with("Tgid:"))?;
    let token = line.split_whitespace().nth(1)?;
    token.parse::<u32>().ok()
}

/// Parse starttime (field 22, 0-indexed) from `/proc/<tgid>/stat`.
///
/// The `stat` file is a single line with space-separated fields. Field 2
/// is the comm wrapped in parentheses (which may contain spaces), so we
/// skip past the closing `)` and then count fields from there.
/// Field 22 (1-indexed) is starttime in clock ticks since boot.
/// Returns `None` on missing file, parse error, or zombie state.
///
/// The comm field can carry raw (non-UTF-8) bytes, so the contents are
/// decoded lossily: the numeric fields around it are ASCII and keep
/// their positions.
pub fn read_starttime_from_stat(path: &Path) -> Option<u64> {
    let bytes = std::fs::read(path).ok()?;
    let text = String::from_utf8_lossy(&bytes);
    parse_starttime_from_stat_text(&text)
}

fn parse_starttime_from_stat_text(text: &str) -> Option<u64> {
    // Find the closing ')' of the comm field (field 2).
    let after_comm = text.rfind(')')? + 1;
    let rest = text.get(after_comm..)?;
    // Fields after comm: state(3), ppid(4), ... starttime is field 22.
    // After the `)`, fields 3..N are space-separated. starttime is
    // the 20th token after `)` (field 22 - 2 = 20, but 0-indexed = 19).
    let token = rest.split_whitespace().nth(19)?;
    token.parse::<u64>().ok()
}

/// Read a `/proc/<tgid>/comm`-style file and normalize its contents.
///
/// Public so tests can drive the parser against a temporary file
/// without involving `/proc`. Returns `None` on missing file, I/O
/// error, non-UTF-8 contents, or empty result after newline stripping.
pub fn read_comm_file(path: &Path) -> Option<String> {
    let bytes = std::fs::read(path).ok()?;
    let mut s = String::from_utf8(bytes).ok()?;
    if s.ends_with('\n') {
        s.pop();
    }
    if s.is_empty() {
        return None;
    }
    Some(s)
}

/// Outcome of a trusted-writer gate evaluation.
///
/// The gate returns the same enum for every code path so the policy
/// site can render a deterministic audit `detail` string and tests can
/// pin the failure mode.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum TrustedWriterDecision {
    Disabled,
    // --- Production: executable identity ---
    AllowedByExecutable { path: PathBuf, file_id: FileId },
    DeniedExecutableUnresolved,
    DeniedExecutableMismatch { expected: PathBuf, actual: PathBuf },
    DeniedExecutableFileIdMismatch { expected: FileId, actual: FileId },
    // --- Compatibility: process comm ---
    AllowedByName { name: String },
    DeniedIdentityUnresolved,
    DeniedNameMismatch { actual: String, expected: String },
    DeniedStarttimeMismatch { pid: u32, pinned: u64, actual: u64 },
}

impl TrustedWriterDecision {
    pub fn is_allowed(&self) -> bool {
        matches!(
            self,
            Self::AllowedByExecutable { .. } | Self::AllowedByName { .. }
        )
    }

    pub fn audit_label(&self) -> &'static str {
        match self {
            Self::Disabled => "trusted_writer_disabled",
            Self::AllowedByExecutable { .. } => "trusted_writer_exe_match",
            Self::DeniedExecutableUnresolved => "trusted_writer_exe_unresolved",
            Self::DeniedExecutableMismatch { .. } => "trusted_writer_exe_mismatch",
            Self::DeniedExecutableFileIdMismatch { .. } => "trusted_writer_exe_file_id_mismatch",
            Self::AllowedByName { .. } => "trusted_writer_name_match_compat",
            Self::DeniedIdentityUnresolved => "trusted_writer_identity_unresolved",
            Self::DeniedNameMismatch { .. } => "trusted_writer_name_mismatch",
            Self::DeniedStarttimeMismatch { .. } => "trusted_writer_starttime_mismatch",
        }
    }
}

/// Evaluate the trusted-writer gate for a single FUSE request.
///
/// When executable identity is configured, the gate matches the
/// caller's `/proc/<tgid>/exe` readlink against the configured
/// canonical path and `(dev, ino)` file identity. Process `comm` is
/// NOT consulted for authorization in exe mode. When only the
/// compatibility comm name is configured, the legacy flow applies.
///
/// On first match for a given `pid`, if the resolver provides a
/// `starttime`, the gate caches `(pid, starttime)` in
/// `config.pinned`. On subsequent calls from the same `pid`, if the
/// starttime changed the gate denies — the PID was reused by a
/// different process.
pub fn evaluate_trusted_writer(
    config: &TrustedWriterConfig,
    pid: u32,
    resolver: &dyn ProcessIdentityResolver,
) -> TrustedWriterDecision {
    if !config.is_enabled() {
        return TrustedWriterDecision::Disabled;
    }

    let identity = match resolver.resolve_identity(pid) {
        Some(id) => id,
        None => {
            return if config.is_exe_enabled() {
                TrustedWriterDecision::DeniedExecutableUnresolved
            } else {
                TrustedWriterDecision::DeniedIdentityUnresolved
            };
        }
    };

    if config.is_exe_enabled() {
        return evaluate_exe_identity(config, pid, &identity);
    }

    evaluate_comm_identity(config, pid, &identity)
}

fn evaluate_exe_identity(
    config: &TrustedWriterConfig,
    pid: u32,
    identity: &ProcessIdentity,
) -> TrustedWriterDecision {
    let expected_path = config.expected_exe_path().unwrap();
    let expected_fid = config.expected_exe_file_id().unwrap();

    let actual_path = match identity.exe_path.as_ref() {
        Some(p) => p,
        None => return TrustedWriterDecision::DeniedExecutableUnresolved,
    };
    let actual_fid = match identity.exe_file_id {
        Some(fid) => fid,
        None => return TrustedWriterDecision::DeniedExecutableUnresolved,
    };

    let actual_canon = std::fs::canonicalize(actual_path)
        .ok()
        .unwrap_or_else(|| actual_path.clone());

    if actual_canon != expected_path {
        return TrustedWriterDecision::DeniedExecutableMismatch {
            expected: expected_path.to_path_buf(),
            actual: actual_canon,
        };
    }

    if actual_fid != expected_fid {
        return TrustedWriterDecision::DeniedExecutableFileIdMismatch {
            expected: expected_fid,
            actual: actual_fid,
        };
    }

    if let Err(d) = check_starttime_pin(config, pid, identity) {
        return d;
    }

    TrustedWriterDecision::AllowedByExecutable {
        path: actual_canon,
        file_id: actual_fid,
    }
}

fn evaluate_comm_identity(
    config: &TrustedWriterConfig,
    pid: u32,
    identity: &ProcessIdentity,
) -> TrustedWriterDecision {
    let expected = config.expected_process_name().unwrap();

    if identity.comm != expected {
        return TrustedWriterDecision::DeniedNameMismatch {
            actual: identity.comm.clone(),
            expected: expected.to_string(),
        };
    }

    if let Err(d) = check_starttime_pin(config, pid, identity) {
        return d;
    }

    TrustedWriterDecision::AllowedByName {
        name: identity.comm.clone(),
    }
}

fn check_starttime_pin(
    config: &TrustedWriterConfig,
    pid: u32,
    identity: &ProcessIdentity,
) -> Result<(), TrustedWriterDecision> {
    if let Some(actual_st) = identity.starttime {
        let mut pinned = config.pinned.lock();
        match pinned.get(&pid) {
            Some(&cached_st) if cached_st != actual_st => {
                return Err(TrustedWriterDecision::DeniedStarttimeMismatch {
                    pid,
                    pinned: cached_st,
                    actual: actual_st,
                });
            }
            Some(_) => {}
            None => {
                pinned.insert(pid, actual_st);
            }
        }
    }
    Ok(())
}

/// Default identity resolver shared across the SkillFs runtime when
/// the operator has not provided one. Boxed `Arc` so SkillFs can hold
/// it next to the existing event sink and policy.
pub fn default_identity_resolver() -> Arc<dyn ProcessIdentityResolver> {
    Arc::new(LinuxProcCommResolver::new())
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::sync::Mutex;

    /// Test resolver that returns whatever the test stuffed into it.
    #[derive(Default)]
    struct StaticResolver {
        table: Mutex<std::collections::HashMap<u32, ProcessIdentity>>,
    }

    impl StaticResolver {
        fn insert(&self, pid: u32, name: impl Into<String>) {
            self.table.lock().unwrap().insert(
                pid,
                ProcessIdentity {
                    comm: name.into(),
                    starttime: None,
                    exe_path: None,
                    exe_file_id: None,
                },
            );
        }

        fn insert_with_starttime(&self, pid: u32, name: impl Into<String>, starttime: u64) {
            self.table.lock().unwrap().insert(
                pid,
                ProcessIdentity {
                    comm: name.into(),
                    starttime: Some(starttime),
                    exe_path: None,
                    exe_file_id: None,
                },
            );
        }

        fn insert_with_exe(
            &self,
            pid: u32,
            name: impl Into<String>,
            starttime: Option<u64>,
            exe_path: PathBuf,
            file_id: FileId,
        ) {
            self.table.lock().unwrap().insert(
                pid,
                ProcessIdentity {
                    comm: name.into(),
                    starttime,
                    exe_path: Some(exe_path),
                    exe_file_id: Some(file_id),
                },
            );
        }
    }

    impl ProcessIdentityResolver for StaticResolver {
        fn resolve_identity(&self, pid: u32) -> Option<ProcessIdentity> {
            self.table.lock().unwrap().get(&pid).cloned()
        }
    }

    #[test]
    fn default_config_is_disabled() {
        let cfg = TrustedWriterConfig::default();
        assert!(!cfg.is_enabled());
        assert!(cfg.expected_process_name().is_none());
    }

    #[test]
    fn empty_or_whitespace_process_name_is_normalized_to_disabled() {
        for name in ["", "   ", "\t", "\n"] {
            let cfg = TrustedWriterConfig::with_process_name(name);
            assert!(!cfg.is_enabled(), "name {name:?} must not enable the gate");
            assert!(cfg.expected_process_name().is_none());
        }
    }

    #[test]
    fn configured_process_name_is_round_trippable() {
        let cfg = TrustedWriterConfig::with_process_name("agent-sec-cli");
        assert!(cfg.is_enabled());
        assert_eq!(cfg.expected_process_name(), Some("agent-sec-cli"));
    }

    #[test]
    fn disabled_config_decides_disabled_regardless_of_resolver() {
        let resolver = StaticResolver::default();
        resolver.insert(42, "agent-sec-cli");
        let cfg = TrustedWriterConfig::disabled();
        let d = evaluate_trusted_writer(&cfg, 42, &resolver);
        assert_eq!(d, TrustedWriterDecision::Disabled);
        assert!(!d.is_allowed());
        assert_eq!(d.audit_label(), "trusted_writer_disabled");
    }

    #[test]
    fn matching_name_allows() {
        let resolver = StaticResolver::default();
        resolver.insert(42, "agent-sec-cli");
        let cfg = TrustedWriterConfig::with_process_name("agent-sec-cli");
        let d = evaluate_trusted_writer(&cfg, 42, &resolver);
        assert!(d.is_allowed());
        match d {
            TrustedWriterDecision::AllowedByName { name } => {
                assert_eq!(name, "agent-sec-cli");
            }
            other => panic!("expected AllowedByName, got {other:?}"),
        }
    }

    #[test]
    fn mismatching_name_denies() {
        let resolver = StaticResolver::default();
        resolver.insert(42, "bash");
        let cfg = TrustedWriterConfig::with_process_name("agent-sec-cli");
        let d = evaluate_trusted_writer(&cfg, 42, &resolver);
        assert!(!d.is_allowed());
        match d {
            TrustedWriterDecision::DeniedNameMismatch { actual, expected } => {
                assert_eq!(actual, "bash");
                assert_eq!(expected, "agent-sec-cli");
            }
            other => panic!("expected DeniedNameMismatch, got {other:?}"),
        }
    }

    #[test]
    fn unresolved_pid_denies() {
        let resolver = StaticResolver::default();
        // Pid 99 is not in the table.
        let cfg = TrustedWriterConfig::with_process_name("agent-sec-cli");
        let d = evaluate_trusted_writer(&cfg, 99, &resolver);
        assert_eq!(d, TrustedWriterDecision::DeniedIdentityUnresolved);
        assert!(!d.is_allowed());
        assert_eq!(d.audit_label(), "trusted_writer_identity_unresolved");
    }

    #[test]
    fn read_comm_file_strips_trailing_newline() {
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("comm");
        std::fs::write(&path, "agent-sec-cli\n").unwrap();
        assert_eq!(
            read_comm_file(&path).as_deref(),
            Some("agent-sec-cli"),
            "newline must be stripped"
        );
    }

    #[test]
    fn read_comm_file_handles_missing_file() {
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("does-not-exist");
        assert!(read_comm_file(&path).is_none());
    }

    #[test]
    fn read_comm_file_rejects_empty_content() {
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("comm");
        std::fs::write(&path, "").unwrap();
        assert!(read_comm_file(&path).is_none());
        std::fs::write(&path, "\n").unwrap();
        assert!(
            read_comm_file(&path).is_none(),
            "newline-only content must be rejected"
        );
    }

    #[test]
    fn read_comm_file_rejects_non_utf8() {
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("comm");
        std::fs::write(&path, [0xff, 0xfe, b'\n']).unwrap();
        assert!(read_comm_file(&path).is_none());
    }

    /// Sanity check that the `/proc/<tgid>/comm` path shape is what we
    /// document. The path is hard-coded by Linux; this test pins
    /// the formatter so a refactor cannot accidentally change it
    /// without tripping a unit test.
    #[cfg(target_os = "linux")]
    #[test]
    fn linux_proc_comm_path_format_is_pinned() {
        assert_eq!(
            LinuxProcCommResolver::comm_path(1234),
            std::path::PathBuf::from("/proc/1234/comm")
        );
    }

    /// Same pinning for the status path the resolver consults to
    /// follow a TID back to its TGID.
    #[cfg(target_os = "linux")]
    #[test]
    fn linux_proc_status_path_format_is_pinned() {
        assert_eq!(
            LinuxProcCommResolver::status_path(5678),
            std::path::PathBuf::from("/proc/5678/status")
        );
    }

    #[test]
    fn parse_tgid_from_status_text_extracts_tgid() {
        let text = "\
Name:\twriter
Umask:\t0022
State:\tR (running)
Tgid:\t4242
Ngid:\t0
Pid:\t4243
PPid:\t1
";
        assert_eq!(super::parse_tgid_from_status_text(text), Some(4242));
    }

    #[test]
    fn parse_tgid_from_status_text_handles_missing_line() {
        let text = "Name:\twriter\nPid:\t1\n";
        assert!(super::parse_tgid_from_status_text(text).is_none());
    }

    #[test]
    fn parse_tgid_from_status_text_rejects_malformed_value() {
        let text = "Tgid:\tnot-an-integer\n";
        assert!(super::parse_tgid_from_status_text(text).is_none());
    }

    #[test]
    fn read_tgid_from_status_handles_missing_file() {
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("status");
        assert!(read_tgid_from_status(&path).is_none());
    }

    #[test]
    fn read_tgid_from_status_round_trips_through_disk() {
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("status");
        std::fs::write(&path, "Name:\twriter\nTgid:\t101\nPid:\t102\n").unwrap();
        assert_eq!(read_tgid_from_status(&path), Some(101));
    }

    /// The kernel allows raw bytes in a process name and echoes them in
    /// the `Name:` line of `/proc/<pid>/status`; the `Tgid:` line the
    /// parser extracts stays ASCII, so a decode accident in `Name:`
    /// must not defeat identity resolution.
    #[test]
    fn read_tgid_from_status_survives_a_non_utf8_name() {
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("status");
        std::fs::write(&path, b"Name:\tledger\xff\nTgid:\t42\nPid:\t42\n").unwrap();
        assert_eq!(
            read_tgid_from_status(&path),
            Some(42),
            "a non-UTF-8 Name: line must not defeat the Tgid: parse"
        );
    }

    /// The current process's own pid is always resolvable on Linux,
    /// so the live resolver should at least produce *some* name. We do
    /// not pin the value — different test runners (`cargo test`,
    /// custom harnesses) yield different `comm` strings — but a
    /// `Some(_)` result is enough to prove the resolver wires through.
    #[cfg(target_os = "linux")]
    #[test]
    fn linux_proc_comm_resolver_finds_self() {
        let resolver = LinuxProcCommResolver::new();
        let pid = std::process::id();
        let identity = resolver.resolve_identity(pid);
        assert!(
            identity.is_some(),
            "self-pid resolution must succeed on Linux; got {identity:?}"
        );
        let id = identity.unwrap();
        assert!(!id.comm.is_empty());
        assert!(
            id.starttime.is_some(),
            "starttime should be available for self"
        );
    }

    #[test]
    fn parse_starttime_from_stat_text_extracts_field_22() {
        // Real /proc/<pid>/stat line (comm may contain spaces/parens).
        let text = "4242 (agent-sec-cli) S 1 4242 4242 0 -1 4194304 100 0 0 0 10 5 0 0 20 0 1 0 123456789 12345678 100 18446744073709551615 0 0 0 0 0 0 0 0 0 0 0 0 17 0 0 0 0 0 0";
        assert_eq!(super::parse_starttime_from_stat_text(text), Some(123456789));
    }

    #[test]
    fn parse_starttime_from_stat_text_handles_comm_with_parens() {
        let text = "1234 (my (weird) proc) S 1 1234 1234 0 -1 0 0 0 0 0 0 0 0 0 20 0 1 0 999 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0";
        assert_eq!(super::parse_starttime_from_stat_text(text), Some(999));
    }

    #[test]
    fn parse_starttime_from_stat_text_returns_none_for_truncated() {
        let text = "4242 (short) S 1";
        assert!(super::parse_starttime_from_stat_text(text).is_none());
    }

    #[test]
    fn read_starttime_from_stat_handles_missing_file() {
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("stat");
        assert!(read_starttime_from_stat(&path).is_none());
    }

    #[test]
    fn read_starttime_from_stat_round_trips_through_disk() {
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("stat");
        std::fs::write(&path, "100 (test) S 1 100 100 0 -1 0 0 0 0 0 0 0 0 0 20 0 1 0 42 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0\n").unwrap();
        assert_eq!(read_starttime_from_stat(&path), Some(42));
    }

    /// `/proc/<tgid>/stat` wraps `comm` (field 2) in parentheses, and the
    /// kernel lets those bytes be non-UTF-8. The fields around it are
    /// ASCII and keep their positions, so decoding the whole file must
    /// not turn starttime resolution into `None`.
    #[test]
    fn read_starttime_from_stat_survives_a_non_utf8_comm() {
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("stat");
        std::fs::write(
            &path,
            b"4242 (ledger\xa0) S 7 4242 4242 0 -1 4194560 100 0 0 0 10 5 0 0 20 0 1 0 99999 1000 100 0 0 0 0 0 0 0 0 0 0 0 0 17 0 0 0 0 0 0\n",
        )
        .unwrap();
        assert_eq!(
            read_starttime_from_stat(&path),
            Some(99999),
            "a non-UTF-8 comm must not defeat the starttime parse"
        );
    }

    #[test]
    fn identity_with_starttime_resolves() {
        let resolver = StaticResolver::default();
        resolver.insert_with_starttime(42, "agent-sec-cli", 123456);
        let cfg = TrustedWriterConfig::with_process_name("agent-sec-cli");
        let d = evaluate_trusted_writer(&cfg, 42, &resolver);
        assert!(d.is_allowed());
    }

    #[test]
    fn starttime_pins_on_first_match_and_allows_repeat() {
        let resolver = StaticResolver::default();
        resolver.insert_with_starttime(42, "agent-sec-cli", 100);
        let cfg = TrustedWriterConfig::with_process_name("agent-sec-cli");
        assert!(evaluate_trusted_writer(&cfg, 42, &resolver).is_allowed());
        assert!(evaluate_trusted_writer(&cfg, 42, &resolver).is_allowed());
    }

    #[test]
    fn starttime_mismatch_denies_pid_reuse() {
        let resolver = StaticResolver::default();
        resolver.insert_with_starttime(42, "agent-sec-cli", 100);
        let cfg = TrustedWriterConfig::with_process_name("agent-sec-cli");
        assert!(evaluate_trusted_writer(&cfg, 42, &resolver).is_allowed());

        // PID 42 reused by a different process with the same comm but different starttime
        resolver.insert_with_starttime(42, "agent-sec-cli", 200);
        let d = evaluate_trusted_writer(&cfg, 42, &resolver);
        assert!(!d.is_allowed());
        assert_eq!(d.audit_label(), "trusted_writer_starttime_mismatch");
        match d {
            TrustedWriterDecision::DeniedStarttimeMismatch {
                pid,
                pinned,
                actual,
            } => {
                assert_eq!(pid, 42);
                assert_eq!(pinned, 100);
                assert_eq!(actual, 200);
            }
            other => panic!("expected DeniedStarttimeMismatch, got {other:?}"),
        }
    }

    #[test]
    fn no_starttime_skips_pin_verification() {
        let resolver = StaticResolver::default();
        resolver.insert(42, "agent-sec-cli");
        let cfg = TrustedWriterConfig::with_process_name("agent-sec-cli");
        assert!(evaluate_trusted_writer(&cfg, 42, &resolver).is_allowed());
        assert!(evaluate_trusted_writer(&cfg, 42, &resolver).is_allowed());
    }

    #[test]
    fn different_pids_pinned_independently() {
        let resolver = StaticResolver::default();
        resolver.insert_with_starttime(42, "agent-sec-cli", 100);
        resolver.insert_with_starttime(43, "agent-sec-cli", 200);
        let cfg = TrustedWriterConfig::with_process_name("agent-sec-cli");
        assert!(evaluate_trusted_writer(&cfg, 42, &resolver).is_allowed());
        assert!(evaluate_trusted_writer(&cfg, 43, &resolver).is_allowed());
    }

    // -----------------------------------------------------------------------
    // Executable identity tests
    // -----------------------------------------------------------------------

    fn test_exe_path() -> PathBuf {
        PathBuf::from("/usr/bin/agent-sec-cli")
    }

    fn test_file_id() -> FileId {
        FileId { dev: 100, ino: 200 }
    }

    #[test]
    fn exe_match_allows() {
        let resolver = StaticResolver::default();
        let path = test_exe_path();
        let fid = test_file_id();
        resolver.insert_with_exe(42, "agent-sec-cli", None, path.clone(), fid);
        let cfg = TrustedWriterConfig::with_executable(path.clone(), fid);
        let d = evaluate_trusted_writer(&cfg, 42, &resolver);
        assert!(d.is_allowed());
        match d {
            TrustedWriterDecision::AllowedByExecutable { file_id, .. } => {
                assert_eq!(file_id, fid);
            }
            other => panic!("expected AllowedByExecutable, got {other:?}"),
        }
        assert_eq!(d.audit_label(), "trusted_writer_exe_match");
    }

    #[test]
    fn exe_path_mismatch_denies() {
        let resolver = StaticResolver::default();
        let fid = test_file_id();
        resolver.insert_with_exe(
            42,
            "other",
            None,
            PathBuf::from("/usr/bin/other"),
            FileId { dev: 999, ino: 999 },
        );
        let cfg = TrustedWriterConfig::with_executable(test_exe_path(), fid);
        let d = evaluate_trusted_writer(&cfg, 42, &resolver);
        assert!(!d.is_allowed());
        assert_eq!(d.audit_label(), "trusted_writer_exe_mismatch");
    }

    #[test]
    fn exe_file_id_mismatch_denies() {
        let resolver = StaticResolver::default();
        let path = test_exe_path();
        let expected_fid = test_file_id();
        let actual_fid = FileId { dev: 100, ino: 999 };
        resolver.insert_with_exe(42, "agent-sec-cli", None, path.clone(), actual_fid);
        let cfg = TrustedWriterConfig::with_executable(path, expected_fid);
        let d = evaluate_trusted_writer(&cfg, 42, &resolver);
        assert!(!d.is_allowed());
        match d {
            TrustedWriterDecision::DeniedExecutableFileIdMismatch { expected, actual } => {
                assert_eq!(expected, expected_fid);
                assert_eq!(actual, actual_fid);
            }
            other => panic!("expected DeniedExecutableFileIdMismatch, got {other:?}"),
        }
    }

    #[test]
    fn exe_unresolved_denies() {
        let resolver = StaticResolver::default();
        resolver.insert(42, "agent-sec-cli");
        let cfg = TrustedWriterConfig::with_executable(test_exe_path(), test_file_id());
        let d = evaluate_trusted_writer(&cfg, 42, &resolver);
        assert!(!d.is_allowed());
        assert_eq!(d.audit_label(), "trusted_writer_exe_unresolved");
    }

    #[test]
    fn exe_identity_unresolved_pid_denies() {
        let resolver = StaticResolver::default();
        let cfg = TrustedWriterConfig::with_executable(test_exe_path(), test_file_id());
        let d = evaluate_trusted_writer(&cfg, 99, &resolver);
        assert_eq!(d, TrustedWriterDecision::DeniedExecutableUnresolved);
    }

    #[test]
    fn exe_configured_comm_match_but_exe_mismatch_denies() {
        let resolver = StaticResolver::default();
        let fid = test_file_id();
        resolver.insert_with_exe(
            42,
            "agent-sec-cli",
            None,
            PathBuf::from("/usr/bin/imposter"),
            FileId { dev: 1, ino: 1 },
        );
        let cfg = TrustedWriterConfig::with_executable_and_compat_name(
            test_exe_path(),
            fid,
            "agent-sec-cli",
        );
        let d = evaluate_trusted_writer(&cfg, 42, &resolver);
        assert!(
            !d.is_allowed(),
            "exe mismatch must deny even when comm matches"
        );
    }

    #[test]
    fn exe_and_comm_both_match_uses_exe_decision() {
        let resolver = StaticResolver::default();
        let path = test_exe_path();
        let fid = test_file_id();
        resolver.insert_with_exe(42, "agent-sec-cli", None, path.clone(), fid);
        let cfg = TrustedWriterConfig::with_executable_and_compat_name(path, fid, "agent-sec-cli");
        let d = evaluate_trusted_writer(&cfg, 42, &resolver);
        assert!(d.is_allowed());
        assert!(
            matches!(d, TrustedWriterDecision::AllowedByExecutable { .. }),
            "must be AllowedByExecutable, not AllowedByName"
        );
    }

    #[test]
    fn comm_only_still_works_as_compat() {
        let resolver = StaticResolver::default();
        resolver.insert(42, "agent-sec-cli");
        let cfg = TrustedWriterConfig::with_process_name("agent-sec-cli");
        let d = evaluate_trusted_writer(&cfg, 42, &resolver);
        assert!(d.is_allowed());
        assert_eq!(d.audit_label(), "trusted_writer_name_match_compat");
    }

    #[test]
    fn exe_with_starttime_mismatch_denies() {
        let resolver = StaticResolver::default();
        let path = test_exe_path();
        let fid = test_file_id();
        resolver.insert_with_exe(42, "agent-sec-cli", Some(100), path.clone(), fid);
        let cfg = TrustedWriterConfig::with_executable(path.clone(), fid);
        assert!(evaluate_trusted_writer(&cfg, 42, &resolver).is_allowed());

        resolver.insert_with_exe(42, "agent-sec-cli", Some(200), path, fid);
        let d = evaluate_trusted_writer(&cfg, 42, &resolver);
        assert!(!d.is_allowed());
        assert_eq!(d.audit_label(), "trusted_writer_starttime_mismatch");
    }

    #[test]
    fn exe_config_accessors() {
        let path = test_exe_path();
        let fid = test_file_id();
        let cfg = TrustedWriterConfig::with_executable(path.clone(), fid);
        assert!(cfg.is_enabled());
        assert!(cfg.is_exe_enabled());
        assert_eq!(cfg.expected_exe_path(), Some(path.as_path()));
        assert_eq!(cfg.expected_exe_file_id(), Some(fid));
        assert!(cfg.expected_process_name().is_none());
    }

    #[cfg(target_os = "linux")]
    #[test]
    fn linux_resolver_populates_exe_fields() {
        let resolver = LinuxProcCommResolver::new();
        let pid = std::process::id();
        let identity = resolver.resolve_identity(pid).expect("self-resolution");
        assert!(identity.exe_path.is_some(), "exe_path must be populated");
        assert!(
            identity.exe_file_id.is_some(),
            "exe_file_id must be populated"
        );
    }

    /// A ledger writer can be exec'ed from a raw-byte path: the kernel
    /// lets the basename carry non-UTF-8 bytes and copies it into `comm`,
    /// so the `Name:` line of `/proc/<pid>/status` and `/proc/<tgid>/comm`
    /// both fail strict UTF-8 decoding. The configured executable still
    /// has to be admitted by the exe gate, and the comm gate must keep
    /// denying the undecodable name.
    #[cfg(target_os = "linux")]
    #[test]
    fn linux_resolver_survives_a_non_utf8_comm() {
        use std::os::unix::ffi::OsStrExt;
        use std::process::Stdio;

        let dir = tempfile::tempdir().unwrap();
        let exe = dir.path().join(std::ffi::OsStr::from_bytes(b"ledgerw\xff"));
        std::fs::copy("/bin/sleep", &exe).expect("copy sleep");
        let exe_canon = std::fs::canonicalize(&exe).expect("canonicalize copy");
        let mut child = std::process::Command::new(&exe)
            .arg("30")
            .stdout(Stdio::null())
            .spawn()
            .expect("spawn writer");
        let pid = child.id();

        // `Command::spawn` may return before the kernel publishes the new
        // image's comm; poll the raw bytes with a bounded deadline so the
        // assertions cannot observe the parent's UTF-8 comm.
        let comm_path = LinuxProcCommResolver::comm_path(pid);
        let deadline = std::time::Instant::now() + std::time::Duration::from_secs(10);
        loop {
            if std::fs::read(&comm_path).is_ok_and(|bytes| bytes == b"ledgerw\xff\n") {
                break;
            }
            assert!(
                std::time::Instant::now() < deadline,
                "{comm_path:?} never showed the raw-byte comm: {:?}",
                std::fs::read(&comm_path)
            );
            std::thread::sleep(std::time::Duration::from_millis(1));
        }

        let resolver = LinuxProcCommResolver::new();
        let identity = resolver.resolve_identity(pid);
        let identity = match identity {
            Some(id) => id,
            None => {
                child.kill().ok();
                child.wait().ok();
                panic!("a non-UTF-8 comm must not defeat identity resolution");
            }
        };

        // exe mode: the configured executable still passes unchanged.
        let fid = identity.exe_file_id.expect("file id for the exec'ed copy");
        let cfg = TrustedWriterConfig::with_executable(exe_canon, fid);
        let d = evaluate_trusted_writer(&cfg, pid, &resolver);
        assert!(
            d.is_allowed(),
            "the configured executable must still be allowed, got {d:?}"
        );

        // comm mode: the undecodable name can never equal the configured
        // one, so the compatibility gate keeps denying.
        let cfg = TrustedWriterConfig::with_process_name("ledgerw");
        let d = evaluate_trusted_writer(&cfg, pid, &resolver);
        assert!(
            !d.is_allowed(),
            "comm mode must keep denying an undecodable comm, got {d:?}"
        );

        // exe mode with a different configured binary: still denied even
        // though identity resolution now succeeds.
        let cfg = TrustedWriterConfig::with_executable(
            PathBuf::from("/nonexistent/other-binary"),
            FileId { dev: 0, ino: 0 },
        );
        let d = evaluate_trusted_writer(&cfg, pid, &resolver);
        assert!(!d.is_allowed());
        assert_eq!(d.audit_label(), "trusted_writer_exe_mismatch");

        child.kill().ok();
        child.wait().ok();
    }

    /// Statting the symlink directly (instead of the path string returned by
    /// `read_link`) follows the symlink's actual target inode. A relative
    /// symlink whose target only exists next to the link — not relative to the
    /// caller's working directory — proves `resolve_exe_from_link` stats
    /// `exe_link` itself rather than re-resolving the raw readlink string.
    #[cfg(target_os = "linux")]
    #[test]
    fn resolve_exe_from_link_stats_symlink_not_resolved_path_string() {
        use std::os::unix::fs::{MetadataExt, symlink};

        let dir = tempfile::tempdir().unwrap();
        let target_name = "skillfs_trusted_writer_rel_target_bin";
        let real_target = dir.path().join(target_name);
        std::fs::write(&real_target, b"real-image").unwrap();
        let real_meta = std::fs::metadata(&real_target).unwrap();

        let link = dir.path().join("exe");
        symlink(target_name, &link).unwrap();

        let (resolved_path, file_id) =
            resolve_exe_from_link(&link).expect("statting exe_link directly must succeed");
        assert_eq!(resolved_path, PathBuf::from(target_name));
        assert_eq!(
            file_id,
            FileId {
                dev: real_meta.dev(),
                ino: real_meta.ino(),
            }
        );
    }

    /// Retries `op` transiently on `ETXTBSY` up to `timeout` while returning
    /// any other error immediately without sleeping.
    #[cfg(target_os = "linux")]
    fn retry_on_etxtbsy<T, F>(timeout: std::time::Duration, mut op: F) -> std::io::Result<T>
    where
        F: FnMut() -> std::io::Result<T>,
    {
        let deadline = std::time::Instant::now() + timeout;
        loop {
            match op() {
                Ok(val) => return Ok(val),
                Err(err)
                    if err.raw_os_error() == Some(libc::ETXTBSY)
                        && std::time::Instant::now() < deadline =>
                {
                    std::thread::sleep(std::time::Duration::from_millis(10));
                }
                Err(err) => return Err(err),
            }
        }
    }

    /// Spawns `command`, retrying transiently on `ETXTBSY` up to `timeout`
    /// while failing immediately on any other error. Parallel test threads
    /// calling `Command::spawn` can briefly inherit the writable fd opened by
    /// `std::fs::copy`, causing `execve` to return `ETXTBSY` until that fork
    /// execs or closes the descriptor.
    #[cfg(target_os = "linux")]
    fn spawn_with_etxtbsy_retry(
        command: &mut std::process::Command,
        timeout: std::time::Duration,
    ) -> std::io::Result<std::process::Child> {
        retry_on_etxtbsy(timeout, || command.spawn())
    }

    /// Deterministic unit test for `retry_on_etxtbsy`: transient `ETXTBSY`
    /// recovers, persistent `ETXTBSY` stops at the bounded timeout, and any
    /// other error fails immediately on the first attempt.
    #[cfg(target_os = "linux")]
    #[test]
    fn retry_on_etxtbsy_retries_bounded_and_fails_fast_on_other_errors() {
        use std::time::{Duration, Instant};

        // Transient ETXTBSY recovers within budget.
        let mut attempts = 0usize;
        let val = retry_on_etxtbsy(Duration::from_secs(2), || {
            attempts += 1;
            if attempts < 3 {
                Err(std::io::Error::from_raw_os_error(libc::ETXTBSY))
            } else {
                Ok(42usize)
            }
        })
        .expect("transient ETXTBSY must recover");
        assert_eq!(val, 42);
        assert_eq!(attempts, 3);

        // Persistent ETXTBSY fails with ETXTBSY once the bounded timeout expires.
        let mut busy_attempts = 0usize;
        let busy_err = retry_on_etxtbsy(Duration::from_millis(35), || {
            busy_attempts += 1;
            Err::<(), _>(std::io::Error::from_raw_os_error(libc::ETXTBSY))
        })
        .expect_err("persistent ETXTBSY must time out");
        assert_eq!(busy_err.raw_os_error(), Some(libc::ETXTBSY));
        assert!(busy_attempts >= 2);

        // Non-ETXTBSY errors fail immediately without sleeping or retrying.
        let mut other_attempts = 0usize;
        let start = Instant::now();
        let other_err = retry_on_etxtbsy(Duration::from_secs(2), || {
            other_attempts += 1;
            Err::<(), _>(std::io::Error::from_raw_os_error(libc::ENOENT))
        })
        .expect_err("non-ETXTBSY error must fail immediately");
        assert_eq!(other_err.raw_os_error(), Some(libc::ENOENT));
        assert_eq!(other_attempts, 1);
        assert!(
            start.elapsed() < Duration::from_millis(500),
            "non-ETXTBSY error should not sleep for retry budget: {:?}",
            start.elapsed()
        );
    }

    /// Regression test for `spawn_with_etxtbsy_retry`: briefly holds and
    /// releases a real writable fd on a copied binary, confirming bounded retry
    /// recovers to run the `/proc/<tgid>/exe` inode assertion and that
    /// non-`ETXTBSY` spawn errors still fail immediately.
    #[cfg(target_os = "linux")]
    #[test]
    fn spawn_with_etxtbsy_retry_recovers_after_writable_fd_release() {
        use std::os::unix::fs::MetadataExt;
        use std::process::Stdio;
        use std::time::{Duration, Instant};

        let dir = tempfile::tempdir().unwrap();
        let bin_path = dir.path().join("busy-writer-bin");
        std::fs::copy("/bin/sleep", &bin_path).expect("copy sleep");
        let bin_canon = std::fs::canonicalize(&bin_path).unwrap();
        let meta = std::fs::metadata(&bin_canon).unwrap();
        let expected_fid = FileId {
            dev: meta.dev(),
            ino: meta.ino(),
        };

        // Hold a writable descriptor open to deterministically induce ETXTBSY.
        let writer = std::fs::OpenOptions::new()
            .write(true)
            .open(&bin_path)
            .expect("open writable fd");

        // Confirm the kernel returns ETXTBSY while the writable fd is open
        // (all native Linux kernels do; WSL1 syscall translation omits it).
        let mut busy_cmd = std::process::Command::new(&bin_path);
        busy_cmd.arg("30").stdout(Stdio::null());
        match spawn_with_etxtbsy_retry(&mut busy_cmd, Duration::from_millis(30)) {
            Err(busy_err) => assert_eq!(busy_err.raw_os_error(), Some(libc::ETXTBSY)),
            Ok(mut probe_child) => {
                probe_child.kill().ok();
                probe_child.wait().ok();
                let wsl1 = std::fs::read_to_string("/proc/version")
                    .is_ok_and(|v| v.contains("Microsoft") && !v.contains("WSL2"));
                assert!(
                    wsl1,
                    "persistently writable binary must fail with ETXTBSY on Linux"
                );
            }
        }

        // Non-ETXTBSY errors must fail immediately without waiting for timeout.
        let missing = dir.path().join("does-not-exist");
        let mut missing_cmd = std::process::Command::new(&missing);
        let start = Instant::now();
        let missing_err = spawn_with_etxtbsy_retry(&mut missing_cmd, Duration::from_secs(2))
            .expect_err("missing executable must fail immediately");
        assert_eq!(missing_err.kind(), std::io::ErrorKind::NotFound);
        assert!(
            start.elapsed() < Duration::from_millis(500),
            "non-ETXTBSY error should not sleep for retry budget: {:?}",
            start.elapsed()
        );

        // Release the writable fd shortly after spawn starts; retry must recover.
        let releaser = std::thread::spawn(move || {
            std::thread::sleep(Duration::from_millis(80));
            drop(writer);
        });

        let mut cmd = std::process::Command::new(&bin_path);
        cmd.arg("30").stdout(Stdio::null());
        let mut child = spawn_with_etxtbsy_retry(&mut cmd, Duration::from_secs(2))
            .expect("spawn must succeed after transient writable fd closes");
        releaser.join().expect("releaser thread panicked");

        let pid = child.id();
        let exe_link = LinuxProcCommResolver::exe_symlink_path(pid);
        let deadline = Instant::now() + Duration::from_secs(10);
        loop {
            if std::fs::read_link(&exe_link).ok().as_deref() == Some(bin_canon.as_path()) {
                break;
            }
            assert!(Instant::now() < deadline, "child never exec'ed");
            std::thread::sleep(Duration::from_millis(1));
        }

        let resolver = LinuxProcCommResolver::new();
        let identity = resolver.resolve_identity(pid);
        child.kill().ok();
        child.wait().ok();

        let identity = identity.expect("running process identity must resolve");
        assert_eq!(identity.exe_file_id, Some(expected_fid));
    }

    /// Replacing the on-disk binary after a process starts must not trick the
    /// resolver into reporting the newly placed file's `(dev, ino)`: statting
    /// `/proc/<tgid>/exe` directly follows the kernel's link to the actually
    /// running image inode.
    #[cfg(target_os = "linux")]
    #[test]
    fn linux_resolver_reports_running_image_inode_after_path_replacement() {
        use std::os::unix::fs::MetadataExt;
        use std::process::Stdio;

        let dir = tempfile::tempdir().unwrap();
        let bin_path = dir.path().join("writer-bin");
        let replacement_path = dir.path().join("replacement-bin");
        std::fs::copy("/bin/sleep", &bin_path).expect("copy sleep");
        std::fs::copy("/bin/sleep", &replacement_path).expect("copy replacement");

        let running_meta = std::fs::metadata(&bin_path).unwrap();
        let running_fid = FileId {
            dev: running_meta.dev(),
            ino: running_meta.ino(),
        };
        let replacement_meta = std::fs::metadata(&replacement_path).unwrap();
        let replacement_fid = FileId {
            dev: replacement_meta.dev(),
            ino: replacement_meta.ino(),
        };
        assert_ne!(running_fid, replacement_fid);

        let mut cmd = std::process::Command::new(&bin_path);
        cmd.arg("30").stdout(Stdio::null());
        let mut child = spawn_with_etxtbsy_retry(&mut cmd, std::time::Duration::from_secs(2))
            .expect("spawn child");
        let pid = child.id();

        // Wait until the kernel has exec'ed `bin_path` before replacing it.
        let exe_link = LinuxProcCommResolver::exe_symlink_path(pid);
        let bin_canon = std::fs::canonicalize(&bin_path).unwrap();
        let deadline = std::time::Instant::now() + std::time::Duration::from_secs(10);
        loop {
            if std::fs::read_link(&exe_link).ok().as_deref() == Some(bin_canon.as_path()) {
                break;
            }
            assert!(std::time::Instant::now() < deadline, "child never exec'ed");
            std::thread::sleep(std::time::Duration::from_millis(1));
        }

        // Atomically swap a different inode onto the same path.
        std::fs::rename(&replacement_path, &bin_path).expect("replace binary");

        let resolver = LinuxProcCommResolver::new();
        let identity = resolver.resolve_identity(pid);
        child.kill().ok();
        child.wait().ok();

        let identity = identity.expect("running process identity must still resolve");
        assert_eq!(
            identity.exe_file_id,
            Some(running_fid),
            "resolver must stat /proc/<tgid>/exe (running inode), not the replaced path"
        );
        assert_ne!(identity.exe_file_id, Some(replacement_fid));

        // Pinning the gate to the replacement binary must reject the running
        // process started from the original inode.
        let cfg = TrustedWriterConfig::with_executable(bin_canon, replacement_fid);
        let decision = evaluate_exe_identity(&cfg, pid, &identity);
        assert!(
            !decision.is_allowed(),
            "running image with old inode must be rejected when replacement is pinned: {decision:?}"
        );
    }

    /// End-to-end mount-namespace bind-mount bypass regression: an
    /// unprivileged child creates a user + mount namespace, bind-mounts an
    /// attacker binary over the pinned trusted binary's canonical path, and
    /// execs it. In the host namespace `readlink(/proc/<pid>/exe)` still
    /// reports the trusted path string, but statting `/proc/<pid>/exe`
    /// directly observes the attacker binary's `(dev, ino)` and denies the
    /// request with `DeniedExecutableFileIdMismatch`.
    #[cfg(target_os = "linux")]
    #[test]
    fn linux_resolver_rejects_unshare_mount_namespace_bind_mount_spoof() {
        use std::os::unix::fs::MetadataExt;
        use std::process::Stdio;

        // Probe whether unprivileged user+mount namespaces are permitted in
        // this environment (some containers/AppArmor profiles/WSL1 disable it).
        let probe = std::process::Command::new("unshare")
            .args(["-Ur", "-m", "true"])
            .stdout(Stdio::null())
            .stderr(Stdio::null())
            .status();
        if !matches!(probe, Ok(status) if status.success()) {
            return;
        }

        let dir = tempfile::tempdir().unwrap();
        let trusted_bin = dir.path().join("trusted-ledger");
        let attacker_bin = dir.path().join("attacker-bin");
        std::fs::copy("/bin/sleep", &trusted_bin).expect("copy trusted");
        std::fs::copy("/bin/sleep", &attacker_bin).expect("copy attacker");
        let trusted_canon = std::fs::canonicalize(&trusted_bin).unwrap();
        let trusted_meta = std::fs::metadata(&trusted_canon).unwrap();
        let trusted_fid = FileId {
            dev: trusted_meta.dev(),
            ino: trusted_meta.ino(),
        };
        let attacker_meta = std::fs::metadata(&attacker_bin).unwrap();
        let attacker_fid = FileId {
            dev: attacker_meta.dev(),
            ino: attacker_meta.ino(),
        };
        assert_ne!(trusted_fid, attacker_fid);

        let ready_file = dir.path().join("ready.pid");
        let mut child = std::process::Command::new("unshare")
            .args([
                "-Ur",
                "-m",
                "sh",
                "-c",
                "set -e; mount --bind \"$1\" \"$2\"; echo $$ > \"$3\"; i=0; while [ $i -lt 50 ]; do \"$2\" 0 2>/dev/null && break; i=$((i+1)); sleep 0.01; done; exec \"$2\" 30",
                "sh",
                attacker_bin.to_str().unwrap(),
                trusted_canon.to_str().unwrap(),
                ready_file.to_str().unwrap(),
            ])
            .stdout(Stdio::null())
            .stderr(Stdio::null())
            .spawn()
            .expect("spawn unshare child");

        let deadline = std::time::Instant::now() + std::time::Duration::from_secs(10);
        let pid = loop {
            if let Ok(text) = std::fs::read_to_string(&ready_file) {
                if let Ok(p) = text.trim().parse::<u32>() {
                    let exe_link = LinuxProcCommResolver::exe_symlink_path(p);
                    if std::fs::read_link(&exe_link).ok().as_deref()
                        == Some(trusted_canon.as_path())
                    {
                        break p;
                    }
                }
            }
            if child.try_wait().ok().flatten().is_some() {
                // Mount bind inside userns failed (e.g. restricted mount policy).
                return;
            }
            assert!(
                std::time::Instant::now() < deadline,
                "unshare child never exec'ed bind-mounted binary"
            );
            std::thread::sleep(std::time::Duration::from_millis(5));
        };

        let resolver = LinuxProcCommResolver::new();
        let identity = resolver.resolve_identity(pid);
        let cfg = TrustedWriterConfig::with_executable(trusted_canon.clone(), trusted_fid);
        let decision = evaluate_trusted_writer(&cfg, pid, &resolver);

        child.kill().ok();
        child.wait().ok();

        let identity = identity.expect("host must resolve unshare child identity");
        assert_eq!(identity.exe_path.as_deref(), Some(trusted_canon.as_path()));
        assert_eq!(
            identity.exe_file_id,
            Some(attacker_fid),
            "must observe attacker inode via /proc/<pid>/exe, not host trusted inode"
        );
        assert_eq!(
            decision,
            TrustedWriterDecision::DeniedExecutableFileIdMismatch {
                expected: trusted_fid,
                actual: attacker_fid,
            }
        );
    }
}
