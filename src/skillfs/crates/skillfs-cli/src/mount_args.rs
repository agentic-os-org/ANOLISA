//! Mount arguments and CLI overrides shared by foreground and managed mounts.

use std::path::PathBuf;

use skillfs_fuse::security::SecurityConfig;

use crate::help_text;

/// Foreground and managed mount options from the public command line.
#[derive(clap::Args, Debug, Default, PartialEq, Eq)]
pub(super) struct Mount {
    /// Directory that stores skill folders, SKILL.md, and skillfs-views.toml.
    #[arg(value_name = "SOURCE", required_unless_present = "config", requires = "mountpoint", help_heading = help_text::HEADING_MOUNT)]
    pub(super) source: Option<PathBuf>,

    /// Directory where SkillFS exposes the virtual /skills view.
    #[arg(value_name = "MOUNTPOINT", required_unless_present = "config", requires = "source", help_heading = help_text::HEADING_MOUNT)]
    pub(super) mountpoint: Option<PathBuf>,

    /// Allow users other than the mounter to access the FUSE mount.
    #[arg(long, help_heading = help_text::HEADING_MOUNT)]
    pub(super) allow_other: bool,

    /// Reject writes through the FUSE mount, including propagated submounts.
    ///
    /// The separate physical source remains writable by its owner.
    #[arg(long, help_heading = help_text::HEADING_MOUNT)]
    pub(super) read_only: bool,

    /// Root visible to readers for paths advertised by skill-discover.
    ///
    /// Set this to the mounted skills directory when readers cannot access
    /// the physical source path, such as a separate workload container.
    #[arg(long, value_name = "PATH", help_heading = help_text::HEADING_MOUNT)]
    pub(super) skill_discover_root: Option<PathBuf>,

    /// Keep SkillFS in the foreground; useful for tests and systemd.
    #[arg(long, help_heading = help_text::HEADING_PROCESS)]
    pub(super) foreground: bool,

    /// Opt in to managed mode: keep the mount alive across gateway
    /// restarts.
    ///
    /// Starts a detached supervisor (in its own session) that holds the
    /// desired state as "mounted" and remounts the FUSE worker if it
    /// exits unexpectedly. The command returns once the mount is ready.
    /// Clear the desired state with `skillfs stop <MOUNTPOINT>`.
    #[arg(long, help_heading = help_text::HEADING_PROCESS)]
    pub(super) managed: bool,

    /// Write the SkillFS process PID after the mount starts.
    ///
    /// Use `kill -TERM $(cat <file>)` to stop the foreground daemon and
    /// unmount cleanly.
    #[arg(long, value_name = "PATH", help_heading = help_text::HEADING_PROCESS)]
    pub(super) pid_file: Option<PathBuf>,

    /// Append best-effort filesystem audit events as JSONL.
    ///
    /// Records policy decisions, link/xattr attempts, selected reads and
    /// writes, and source drift observations. If the path cannot be opened,
    /// startup fails before mounting.
    #[arg(long, value_name = "PATH", help_heading = help_text::HEADING_OBSERVABILITY)]
    pub(super) audit_log: Option<PathBuf>,

    /// Queue size for the audit writer thread.
    ///
    /// `0` uses the built-in default. Only applies with `--audit-log`.
    #[arg(
        long,
        value_name = "N",
        default_value_t = 0,
        help_heading = help_text::HEADING_OBSERVABILITY
    )]
    pub(super) audit_queue_capacity: usize,

    /// Require in-place mounting: SOURCE and MOUNTPOINT must be the same.
    ///
    /// Use this when security policy or audit must cover normal source-path
    /// access. Without it, non-in-place mounts remain allowed but direct
    /// writes to SOURCE bypass SkillFS.
    #[arg(long, help_heading = help_text::HEADING_SECURITY)]
    pub(super) security_mode: bool,

    /// External command used by the legacy scan/resolve security flow.
    ///
    /// SkillFS appends `scan <skill_dir> --json` and
    /// `resolve <skill_dir> --json`. Mutually exclusive with
    /// `--activation-mode file`.
    #[arg(long, value_name = "COMMAND", help_heading = help_text::HEADING_SECURITY)]
    pub(super) decision_command: Option<String>,

    /// Enable the security pipeline.
    ///
    /// Requires either `--decision-command` or `--activation-mode file`.
    /// Without this flag, mounted skills use the default passthrough view.
    #[arg(long, help_heading = help_text::HEADING_SECURITY)]
    pub(super) security: bool,

    /// Write security decision events as JSONL for the legacy flow.
    ///
    /// Only applies with `--security` and `--decision-command`.
    #[arg(long, value_name = "PATH", help_heading = help_text::HEADING_OBSERVABILITY)]
    pub(super) events_log: Option<PathBuf>,

    /// [DEPRECATED / compatibility] Trusted writer process-name
    /// gate. Matches the FUSE caller's process `comm` via
    /// `/proc/<tgid>/comm`. Process `comm` can be spoofed via
    /// `prctl(PR_SET_NAME)` or by exec'ing a same-basename
    /// binary; NOT production-strength. Use
    /// `--trusted-writer-exe` instead.
    #[arg(long, value_name = "NAME", help_heading = help_text::HEADING_TRUSTED_WRITERS)]
    pub(super) trusted_writer: Option<String>,

    /// Recommended trusted writer executable identity gate.
    /// Matches the FUSE caller's `/proc/<tgid>/exe` readlink
    /// against the configured canonical path and on-disk file
    /// identity `(dev, ino)`. Resistant to process-name spoofing.
    /// Requires Linux. The path must exist and be a regular file.
    #[arg(long, value_name = "PATH", help_heading = help_text::HEADING_TRUSTED_WRITERS)]
    pub(super) trusted_writer_exe: Option<PathBuf>,

    /// TOML mount configuration (sources and mountpoint), or legacy security configuration.
    ///
    /// Mount configuration replaces positional paths; security configuration keeps CLI overrides.
    #[arg(long, value_name = "PATH", help_heading = help_text::HEADING_CONFIG)]
    pub(super) config: Option<PathBuf>,

    /// Activation source: `off`, `file`, or `central`.
    ///
    /// `file` reads `<skill_dir>/.skill-meta/activation.json` to decide
    /// whether each skill is current, served from snapshot, or hidden.
    /// `central` reads the schema-v2 contract beneath the trusted central
    /// ledger store (`$XDG_DATA_HOME/agent-sec/skill-ledger/store`).
    /// Requires `--security` and is mutually exclusive with
    /// `--decision-command`.
    #[arg(long, value_name = "MODE", help_heading = help_text::HEADING_LEDGER)]
    pub(super) activation_mode: Option<String>,

    /// Explicit trusted central ledger store root for `--activation-mode central`.
    ///
    /// Must match the administrator-configured daemon `ledger.storeDir`. When
    /// omitted, central mode falls back to `$XDG_DATA_HOME/agent-sec/skill-ledger/store`.
    #[arg(long, value_name = "PATH", help_heading = help_text::HEADING_LEDGER)]
    pub(super) central_store_root: Option<PathBuf>,

    /// Notify a ledger daemon after debounced FUSE mutations.
    ///
    /// SkillFS sends change notifications over this Unix socket. The
    /// daemon owns scan, reconcile, and activation refresh. Requires
    /// `--security --activation-mode file` and is mutually exclusive
    /// with `--decision-command`.
    #[arg(long, value_name = "PATH", help_heading = help_text::HEADING_LEDGER)]
    pub(super) notify_socket: Option<PathBuf>,

    /// Shared-key file used to authenticate the SkillFS notify client.
    #[arg(long, value_name = "PATH", help_heading = help_text::HEADING_LEDGER)]
    pub(super) notify_auth_key_file: Option<PathBuf>,

    /// Write daemon protocol events as JSONL.
    ///
    /// Records debounced FUSE mutations that should be reconciled by an
    /// external ledger daemon. Write failures warn but do not affect FUSE.
    /// Requires `--security --activation-mode file` and is mutually
    /// exclusive with `--decision-command`.
    #[arg(long, value_name = "PATH", help_heading = help_text::HEADING_OBSERVABILITY)]
    pub(super) activation_events_log: Option<PathBuf>,

    /// Activation reload mode: `off` or `poll`.
    ///
    /// `poll` re-reads activation.json / xattr after debounced notify
    /// events and updates active skill mapping without a remount. Requires
    /// `--security --activation-mode file`.
    #[arg(long, value_name = "MODE", help_heading = help_text::HEADING_LEDGER)]
    pub(super) activation_reload_mode: Option<String>,

    /// Private source-side work path for the ledger daemon.
    ///
    /// Use this with in-place security mounts so the daemon can inspect
    /// the live source tree while agents see the FUSE over-mount. SkillFS
    /// validates the path and fails closed if ownership, permissions, or
    /// mount layout are unsafe. Requires `--security --activation-mode
    /// file` and is mutually exclusive with `--decision-command`.
    ///
    /// Recommended location: `/run/user/$UID/skillfs-ledger/...` or
    /// `/run/skillfs-ledger/...`. Do NOT use `/tmp` or `/var/tmp`:
    /// agent-sec-core.service runs with PrivateTmp=true, so a daemon-facing
    /// path there is invisible to the daemon and startup is rejected.
    #[arg(long, value_name = "PATH", help_heading = help_text::HEADING_LEDGER)]
    pub(super) ledger_backing_root: Option<PathBuf>,

    /// Unix domain socket path for the trusted peer control
    /// channel. Overrides the default per-user endpoint
    /// `/run/user/<uid>/skillfs/control.sock`. SkillFS creates a
    /// control socket at this path and accepts connections from
    /// trusted peers. Requires exactly one of `--trusted-peer-exe` or
    /// `--trusted-peer-key-file`. Linux only.
    #[arg(long, value_name = "PATH", help_heading = help_text::HEADING_TRUSTED_PEER)]
    pub(super) control_socket: Option<PathBuf>,

    /// Trusted peer executable path for control socket
    /// authentication. The peer's `/proc/<pid>/exe` must match this
    /// canonical path and its on-disk `(dev, ino)` file identity.
    /// The path must exist and be a regular file. Enables the control
    /// plane; with no `--control-socket` it binds the default per-user
    /// endpoint `/run/user/<uid>/skillfs/control.sock`.
    #[arg(long, value_name = "PATH", help_heading = help_text::HEADING_TRUSTED_PEER)]
    pub(super) trusted_peer_exe: Option<PathBuf>,

    /// Shared-key file for container-safe control socket authentication.
    /// Mutually exclusive with `--trusted-peer-exe`.
    #[arg(long, value_name = "PATH", help_heading = help_text::HEADING_TRUSTED_PEER)]
    pub(super) trusted_peer_key_file: Option<PathBuf>,

    /// Optional trusted peer UID constraint for control
    /// socket authentication. When set, the peer's UID (from
    /// `SO_PEERCRED`) must match this value.
    #[arg(long, value_name = "UID", help_heading = help_text::HEADING_TRUSTED_PEER)]
    pub(super) trusted_peer_uid: Option<u32>,

    /// Optional trusted peer GID constraint for control
    /// socket authentication. When set, the peer's GID (from
    /// `SO_PEERCRED`) must match this value.
    #[arg(long, value_name = "GID", help_heading = help_text::HEADING_TRUSTED_PEER)]
    pub(super) trusted_peer_gid: Option<u32>,

    /// Skill directory layout mode.
    ///
    /// `auto` (default): detect Hermes from source-root markers
    /// (`.bundled_manifest` or `.hub/`), otherwise flat. `flat`: each
    /// top-level directory under SOURCE is a skill containing
    /// SKILL.md. `hermes`: SOURCE is a Hermes hub workspace —
    /// management paths (.hub, .bundled_manifest, .no-bundled-skills)
    /// are passthrough; skills live at category/skill/SKILL.md (and
    /// top-level skill/SKILL.md).
    ///
    /// Hermes mode supports --security --activation-mode file
    /// for nested skill activation and notify, and the read-only
    /// `skill.resolveLiveSource` control socket query. Incompatible
    /// with --decision-command.
    #[arg(long, value_name = "MODE", help_heading = help_text::HEADING_MOUNT)]
    pub(super) skill_layout: Option<String>,
}

impl Mount {
    /// Fill CLI overrides from the frozen security configuration and worker defaults.
    pub(super) fn apply_config(&mut self, config: &SecurityConfig) {
        for (option, fallback) in [
            (&mut self.audit_log, config.audit_log_path()),
            (&mut self.events_log, config.events_log_path()),
            (&mut self.trusted_writer_exe, config.trusted_writer_exe()),
            (&mut self.notify_socket, config.notify_socket_path()),
            (
                &mut self.notify_auth_key_file,
                config.notify_auth_key_file(),
            ),
            (
                &mut self.activation_events_log,
                config.activation_events_log_path(),
            ),
            (&mut self.ledger_backing_root, config.ledger_backing_root()),
            (&mut self.control_socket, config.control_socket_path()),
        ] {
            if option.is_none() {
                *option = fallback.map(PathBuf::from);
            }
        }
        for (option, fallback) in [
            (&mut self.decision_command, config.decision_command()),
            (&mut self.trusted_writer, config.trusted_writer_name()),
            (
                &mut self.skill_layout,
                Some(config.skills_layout().unwrap_or("auto")),
            ),
            (
                &mut self.activation_mode,
                Some(config.activation_mode().as_str()),
            ),
            (
                &mut self.activation_reload_mode,
                Some(config.reload_mode().as_str()),
            ),
        ] {
            if option.is_none() {
                *option = fallback.map(str::to_owned);
            }
        }
        if self.audit_queue_capacity == 0 {
            self.audit_queue_capacity = config.audit_queue_capacity().unwrap_or(0);
        }
        // A CLI authentication selector replaces the two file selectors as a unit.
        if self.trusted_peer_exe.is_none() && self.trusted_peer_key_file.is_none() {
            self.trusted_peer_exe = config.control_socket_trusted_peer_exe().map(PathBuf::from);
            self.trusted_peer_key_file = config
                .control_socket_trusted_peer_key_file()
                .map(PathBuf::from);
        }
        self.trusted_peer_uid = self
            .trusted_peer_uid
            .or(config.control_socket_trusted_peer_uid());
        self.trusted_peer_gid = self
            .trusted_peer_gid
            .or(config.control_socket_trusted_peer_gid());
    }
}
