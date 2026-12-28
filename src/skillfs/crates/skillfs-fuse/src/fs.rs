//! `SkillFs` filesystem implementation.
//!
//! This module owns the `SkillFs` struct, its inherent helper methods,
//! and the single `impl Filesystem for SkillFs` trait block. Per the
//! refactor contract, the trait impl is kept as one block and delegates
//! to inherent methods on `SkillFs`.

use std::collections::HashSet;
use std::path::PathBuf;
use std::sync::Arc;
use std::time::SystemTime;

use fuser::{
    FUSE_ROOT_ID, FileAttr, FileType, Filesystem, ReplyAttr, ReplyData, ReplyDirectory, ReplyEmpty,
    ReplyEntry, ReplyOpen, ReplyStatfs, ReplyXattr, Request,
};
use skillfs_core::os_adapter::OsAdapterStage;
use skillfs_core::transform::{DirectiveStage, TransformPipeline};
use skillfs_core::{SharedSkillStore, env::EnvironmentProfile, views::ViewsConfig};
use tracing::{info, warn};

use crate::handles::HandleManager;
use crate::inode::InodeManager;
use crate::path::SkillLayout;
use crate::security::{
    ActiveSkillResolver, InstallerStagingController, NoopEventSink, NotifyController,
    PendingInstallController, PostPublishGraceController, ProcessIdentityResolver,
    QuietTimeoutController, RefreshController, RuntimeMetricsSink, SecurityPolicy, SkillEventKind,
    SkillEventSink, SkillMetaProtectionPolicy, StagingMatcher, TrustedWriterConfig,
    default_identity_resolver, lifecycle::is_reserved_lifecycle_name,
};
use crate::sync::{ReparseFence, ReparsePause, SyncEvent, spawn_sync_worker};

mod callbacks;
mod discover;
mod events;
mod packages;
mod paths;
pub(crate) use paths::source_root_for_path;
mod policy;
mod read_resolution;
mod transform_cache;

// ---------------------------------------------------------------------------
// Filesystem Implementation
// ---------------------------------------------------------------------------

/// SkillFS FUSE filesystem implementation.
pub struct SkillFs {
    #[allow(dead_code)]
    mountpoint: PathBuf,
    /// Physical source directory (where skillfs-views.toml lives).
    source: PathBuf,
    store: SharedSkillStore,
    packages: Arc<skillfs_core::plugin::PackageStore>,
    package_only: bool,
    handles: HandleManager,
    inodes: InodeManager,
    /// Ordered read-time transform pipeline applied to `SKILL.md` bytes.
    ///
    /// Constructed empty; `mount_inner` enables stages from configuration. The
    /// directive/compiler stage, when enabled, always runs first; the opt-in OS
    /// adapter, when configured, runs second, preserving the fixed
    /// `directive -> os_adapter` order. Either stage may be absent (adapter-only
    /// or fully raw). Built once at mount startup so the per-read hot path only
    /// runs in-memory string work. Environment detection happens only when the
    /// directive stage is enabled.
    transform_pipeline: TransformPipeline,
    transform_cache: transform_cache::TransformCache,
    /// Ceiling for a single `SKILL.md` in bytes: the `max_skill_size` the
    /// store was loaded with. Reads, listings and sync reparses all apply it,
    /// so the mount never serves a file its parser would refuse.
    max_skill_size: u64,
    /// View configuration loaded from skillfs-views.toml (if present).
    views_config: Option<ViewsConfig>,
    /// Hermes enumerates physical directories. Only explicit secondary
    /// assignments can hide a Skill, including Skills added after mount.
    hermes_secondary_only: HashSet<String>,
    /// Optional reader-visible root for paths emitted by `skill-discover`.
    /// `None` keeps the physical source-path output used by local mounts.
    skill_discover_root: Option<PathBuf>,
    /// Pre-opened fd to source dir (in-place mode). Bypasses the FUSE mount
    /// layer so file reads still reach the real inode after over-mounting.
    source_dirfd: Option<Arc<std::fs::File>>,
    /// Whether we are mounted in-place (source == mountpoint).
    in_place: bool,
    /// Skill directory layout mode (flat or hermes).
    skill_layout: SkillLayout,
    /// Channel to send sync events to the background sync worker.
    sync_tx: Option<std::sync::mpsc::Sender<SyncEvent>>,
    /// Per-manifest generation fence shared with the sync worker: a withdraw
    /// bumps the manifest's generation so an in-flight reparse that read the
    /// manifest before the withdraw cannot upsert it back into the store.
    reparse_fence: Arc<ReparseFence>,
    /// Written by the [`Filesystem::init`](fuser::Filesystem::init) callback
    /// (the kernel's FUSE_INIT) when `Some`: this session's readiness and
    /// mount identity, which the background mount entry waits on. `None` on
    /// filesystems mounted through the blocking entries, which have no
    /// waiter.
    session_signal: Option<Arc<crate::mount::SessionSignal>>,
    /// Consumed at INIT so observations are bound to this kernel mount.
    pub(crate) mounted_listing_observer: Option<crate::MountedListingObserver>,
    /// Skill Security policy. The S1 default is
    /// [`SkillMetaProtectionPolicy`], which denies mutating operations
    /// under `.skill-meta/**`. Embedders/tests can swap it for
    /// [`security::PermissivePolicy`] via [`SkillFs::with_policy`].
    policy: Arc<dyn SecurityPolicy>,
    /// Skill Security event sink (Package S0 seam). Default drops events.
    event_sink: Arc<dyn SkillEventSink>,
    /// D1.1 ledger-driven active-skill mapping. When `Some`, the read
    /// paths under `/skills` (readdir, lookup, getattr, open/read)
    /// consult the resolver to decide whether each skill is hidden,
    /// served from the live source, or served from a trusted snapshot
    /// under `.skill-meta/versions/...`. When `None` the pre-D1.1 read
    /// paths are preserved bit-for-bit. Write paths (create, write,
    /// rename, unlink, setattr) intentionally never consult the
    /// resolver — D1.1 is read-only by design; snapshots are read-only
    /// and writes still target the live source.
    active_resolver: Option<Arc<ActiveSkillResolver>>,
    /// Per-skill debounce + refresh controller. When `Some`, successful
    /// mutating FUSE callbacks (`mkdir`, `create`, `write`, `rename`,
    /// `unlink`, `rmdir`, truncate-via-`setattr`) enqueue a debounced
    /// refresh through the External Decision pipeline; the controller
    /// then updates [`Self::active_resolver`] and emits a security
    /// event. Default is `None`. The controller itself filters out
    /// `.skill-meta/**`, `skill-discover`, and lifecycle reserved
    /// roots so observation cannot create a feedback loop with the
    /// ledger's own snapshot writes.
    refresh_controller: Option<Arc<RefreshController>>,
    /// N2 notify controller. When `Some`, successful mutating FUSE
    /// callbacks enqueue debounced `skill_ledger.skillfs_notify_change`
    /// notifications to the external daemon. Notify failure is
    /// diagnostic only and never changes the active resolver.
    notify_controller: Option<Arc<NotifyController>>,
    /// Trusted writer process gate. Default disabled, in
    /// which case `.skill-meta/**` mutation falls through to the
    /// existing [`SkillMetaProtectionPolicy`] deny path. When enabled
    /// the gate compares the FUSE caller pid's resolved process name
    /// against the configured trusted writer name; on match,
    /// `.skill-meta/**` mutation is allowed and an audit
    /// `PolicyDecision` (allowed) record carries
    /// `trusted_writer=<name>` in its `detail` string. The bypass is
    /// scoped strictly to `.skill-meta/**` and never relaxes
    /// lifecycle reservation, virtual paths, `skill-discover`, or
    /// other policy.
    trusted_writer: TrustedWriterConfig,
    /// Identity resolver paired with [`Self::trusted_writer`]. Default
    /// is the Linux `/proc/<pid>/comm` resolver; tests inject a
    /// deterministic in-memory resolver via
    /// [`SkillFs::with_trusted_writer_identity`].
    trusted_writer_identity: Arc<dyn ProcessIdentityResolver>,
    staging_matcher: Option<Arc<StagingMatcher>>,
    staging_controller: Option<Arc<InstallerStagingController>>,
    quiet_timeout_controller: Option<Arc<QuietTimeoutController>>,
    pending_install_controller: Option<Arc<PendingInstallController>>,
    post_publish_controller: Option<Arc<PostPublishGraceController>>,
    /// Best-effort runtime metric delta sink. When `Some`, agent-visible skill
    /// opens emit a `skill_hit` delta and — when an active resolver made a real
    /// security decision — a `policy_allow` / `policy_fallback` / `policy_denied`
    /// delta. Metric emission is best-effort and never changes FUSE behavior.
    runtime_metrics: Option<Arc<RuntimeMetricsSink>>,
}

impl SkillFs {
    /// Create a new SkillFS filesystem.
    ///
    /// `in_place`: the FUSE mount will be placed on `source` itself, so all
    /// physical reads must go through the pre-opened fd (`/proc/self/fd/{n}`)
    /// to bypass the FUSE layer.
    ///
    /// The read-time transform pipeline defaults to the directive/compiler
    /// stage enabled (byte-for-byte compatible with pre-pipeline SkillFS), so
    /// embedders that construct `SkillFs` directly keep compiling `SKILL.md` on
    /// read. This detects the runtime [`EnvironmentProfile`]. Managed mounts go
    /// through [`Self::new_with_pipeline`] instead, which lets `mount_inner`
    /// build an adapter-only or empty pipeline without paying for detection.
    pub fn new(
        mountpoint: PathBuf,
        source: PathBuf,
        store: SharedSkillStore,
        in_place: bool,
    ) -> Self {
        Self::new_with_pipeline(
            mountpoint,
            source,
            store,
            in_place,
            TransformPipeline::directive_only(EnvironmentProfile::detect()),
        )
    }

    /// Crate-internal constructor accepting a preconfigured transform pipeline.
    ///
    /// `mount_inner` uses this to install the pipeline it derived from mount
    /// configuration — enabling the directive stage (and thus environment
    /// detection) only when configured, so an adapter-only or fully-raw mount
    /// never runs `EnvironmentProfile::detect`.
    pub(crate) fn new_with_pipeline(
        mountpoint: PathBuf,
        source: PathBuf,
        store: SharedSkillStore,
        in_place: bool,
        transform_pipeline: TransformPipeline,
    ) -> Self {
        Self::new_with_pipeline_and_staging(
            mountpoint,
            source,
            store,
            in_place,
            transform_pipeline,
            None,
            Default::default(),
            None,
        )
    }

    /// [`Self::new_with_pipeline`] with the staging matcher wired in at
    /// construction, so the background sync worker (spawned here, before
    /// the builder-style setters run) can apply the staging carve-out of
    /// `upsert_checked_replacing_staging` on its re-parse refreshes.
    pub(crate) fn new_with_pipeline_and_staging(
        mountpoint: PathBuf,
        source: PathBuf,
        store: SharedSkillStore,
        in_place: bool,
        transform_pipeline: TransformPipeline,
        staging_matcher: Option<Arc<StagingMatcher>>,
        packages: Arc<skillfs_core::plugin::PackageStore>,
        reparse_pause: Option<ReparsePause>,
    ) -> Self {
        // Disjoint roots make the first package an unambiguous identity
        // for a mount without a writable source or legacy views.
        let package_only = packages.iter().any(|(_, pkg)| pkg.root == source);
        let views_config = if package_only {
            None
        } else {
            ViewsConfig::load(&source)
        };
        if views_config.is_some() {
            info!("loaded skillfs-views.toml from {}", source.display());
        }

        // In in-place mode open the source dir before the mount so we hold an
        // fd that still points at the underlying directory after over-mounting.
        let source_dirfd = if in_place {
            match std::fs::File::open(&source) {
                Ok(f) => {
                    info!(
                        "opened source dirfd for in-place mount: {}",
                        source.display()
                    );
                    Some(Arc::new(f))
                }
                Err(e) => {
                    warn!("failed to open source dirfd ({}): {}", source.display(), e);
                    None
                }
            }
        } else {
            None
        };

        // Spawn the background sync worker. In in-place mode the
        // worker's re-parse I/O keeps addressing the source through the
        // fd alias, while the entries it inserts carry the canonical
        // source-root spelling. The worker keeps the fd alive until it drains the queue.
        let (sync_tx, sync_rx) = std::sync::mpsc::channel();
        let sync_store = store.clone();
        let reparse_fence = Arc::new(ReparseFence::new());
        spawn_sync_worker(
            sync_rx,
            sync_store,
            source.clone(),
            source_dirfd.clone(),
            staging_matcher.clone(),
            reparse_fence.clone(),
            reparse_pause,
        );

        let fs = Self {
            mountpoint,
            source,
            store,
            packages,
            package_only,
            handles: HandleManager::new(),
            inodes: InodeManager::new(),
            transform_pipeline,
            transform_cache: transform_cache::TransformCache::default(),
            max_skill_size: skillfs_core::DEFAULT_MAX_SKILL_SIZE as u64,
            views_config,
            hermes_secondary_only: HashSet::new(),
            skill_discover_root: None,
            source_dirfd,
            in_place,
            skill_layout: SkillLayout::Flat,
            sync_tx: Some(sync_tx),
            reparse_fence,
            session_signal: None,
            mounted_listing_observer: None,
            policy: Arc::new(SkillMetaProtectionPolicy),
            event_sink: Arc::new(NoopEventSink),
            active_resolver: None,
            refresh_controller: None,
            notify_controller: None,
            trusted_writer: TrustedWriterConfig::disabled(),
            trusted_writer_identity: default_identity_resolver(),
            staging_matcher,
            staging_controller: None,
            quiet_timeout_controller: None,
            pending_install_controller: None,
            post_publish_controller: None,
            runtime_metrics: None,
        };

        // In normal mode pre-populate the /skills inode.
        // In in-place mode the root IS the skills dir — no sub-inode needed.
        if !in_place {
            fs.inodes
                .allocate("/skills", FileType::Directory, FUSE_ROOT_ID);
        }

        if !package_only {
            fs.inodes
                .allocate("/.skillfs-inbox", FileType::Directory, FUSE_ROOT_ID);
        }

        fs
    }

    /// Set the per-file `SKILL.md` ceiling to the `max_skill_size` of the
    /// [`skillfs_core::ParseConfig`] the store was loaded with. The default is
    /// [`skillfs_core::DEFAULT_MAX_SKILL_SIZE`].
    pub fn with_max_skill_size(mut self, max_skill_size: usize) -> Self {
        self.max_skill_size = max_skill_size as u64;
        self
    }

    /// Override the Skill Security policy. The S1 default is
    /// [`SkillMetaProtectionPolicy`]; tests/embedders that need fully
    /// permissive behaviour can plug in
    /// [`security::PermissivePolicy`] here.
    ///
    /// Builder-style; preserves backward compatibility with the existing
    /// `SkillFs::new` callers that do not configure security.
    pub fn with_policy(mut self, policy: Arc<dyn SecurityPolicy>) -> Self {
        self.policy = policy;
        self
    }

    /// Override the Skill Security event sink. Default is [`NoopEventSink`].
    pub fn with_event_sink(mut self, sink: Arc<dyn SkillEventSink>) -> Self {
        self.event_sink = sink;
        self
    }

    /// Advertise secondary skills through a reader-visible view root.
    ///
    /// Each `skill-discover` `source_path` becomes
    /// `<root>/<skill-name>/SKILL.md`. This is useful when readers share the
    /// FUSE view but cannot access the physical source directory. Without this
    /// override, `skill-discover` retains its physical-path output.
    pub fn with_skill_discover_root(mut self, root: PathBuf) -> Self {
        self.skill_discover_root = Some(root);
        self
    }

    /// Attach a D1.1 ledger-driven active-skill resolver.
    ///
    /// When attached, the `/skills` read paths (readdir, lookup, getattr,
    /// open/read of `SKILL.md` and ordinary passthrough files) consult the
    /// resolver to decide visibility and which physical directory backs
    /// each skill:
    ///
    /// * [`ActiveTarget::Current`] — read the live source directory
    ///   (same behavior as the no-resolver default).
    /// * [`ActiveTarget::Snapshot`] — read the trusted snapshot
    ///   directory under `<skill>/.skill-meta/versions/...`.
    ///   `SKILL.md` reads still go through
    ///   [`compiler::compile`] but against the snapshot's `SKILL.md`,
    ///   preserving the compiled-read semantics demanded by the
    ///   invariants section of `CLAUDE.md`.
    /// * [`ActiveTarget::Hidden`] — the skill is omitted from
    ///   `/skills` readdir and `lookup` returns `ENOENT`.
    ///
    /// Skills that are present in the store but absent from the
    /// resolver default to **hidden** by default: the security flow wants
    /// "not certified yet" skills to be invisible until the ledger
    /// explicitly publishes a decision.
    ///
    /// The skill-discover virtual skill is never gated by the resolver
    /// — it remains visible and read-only so operators always have an
    /// entry point to inspect secondary views.
    ///
    /// Write paths (create / write / rename / unlink / setattr / mkdir
    /// / rmdir / symlink / link / mknod / xattr) intentionally do
    /// **not** consult the resolver in D1.1 — writes still target the
    /// live source and snapshots are strictly read-only.
    pub fn with_active_resolver(mut self, resolver: Arc<ActiveSkillResolver>) -> Self {
        self.active_resolver = Some(resolver);
        self
    }

    /// Attach a per-skill debounce refresh controller. After successful
    /// mutating FUSE operations on ordinary skill paths, SkillFS calls
    /// [`RefreshController::observe_mutation`] with the owning
    /// skill, the relative path, and a [`MutationKind`] tag; the
    /// controller debounces per skill and runs the External Decision
    /// pipeline on its own worker.
    ///
    /// Without this builder call SkillFS behaves exactly as before
    /// even when an [`ActiveSkillResolver`] is attached. The controller
    /// respects skill-discover, lifecycle reserved roots, and
    /// `.skill-meta/**` paths internally so the FUSE wiring does not
    /// need to repeat those filters.
    pub fn with_refresh_controller(mut self, controller: Arc<RefreshController>) -> Self {
        self.refresh_controller = Some(controller);
        self
    }

    #[deprecated(note = "use with_refresh_controller")]
    pub fn with_demo_refresh_controller(self, controller: Arc<RefreshController>) -> Self {
        self.with_refresh_controller(controller)
    }

    /// Attach an N2 notify controller. After successful mutating FUSE
    /// operations, the controller debounces per skill and sends
    /// `skill_ledger.skillfs_notify_change` to the external daemon.
    /// Notify failure is diagnostic only and never changes the active
    /// resolver.
    pub fn with_notify_controller(mut self, controller: Arc<NotifyController>) -> Self {
        self.notify_controller = Some(controller);
        self
    }

    /// Configure the Trusted writer gate.
    ///
    /// When `config` is enabled (`expected_process_name = Some(...)`),
    /// `.skill-meta/**` mutation requests whose FUSE-caller pid
    /// resolves to the configured process name are allowed despite
    /// [`SkillMetaProtectionPolicy`] denying them. The bypass is
    /// strictly scoped to `.skill-meta/**`; lifecycle reserved roots,
    /// virtual paths, `skill-discover`, xattr policy, symlink/link/FIFO
    /// policy, and every non-`.skill-meta` write surface are
    /// unaffected. Default is disabled.
    pub fn with_trusted_writer(mut self, config: TrustedWriterConfig) -> Self {
        self.trusted_writer = config;
        self
    }

    /// Override the identity resolver used together with
    /// [`Self::with_trusted_writer`]. Default is
    /// [`security::LinuxProcCommResolver`] (Linux-only); non-Linux
    /// targets resolve to `None`, which the gate treats as deny.
    /// Tests inject a deterministic resolver here.
    pub fn with_trusted_writer_identity(
        mut self,
        resolver: Arc<dyn ProcessIdentityResolver>,
    ) -> Self {
        self.trusted_writer_identity = resolver;
        self
    }

    pub fn with_staging_matcher(mut self, matcher: Arc<StagingMatcher>) -> Self {
        self.staging_matcher = Some(matcher);
        self
    }

    /// Attach this session's signal: written once the kernel delivers
    /// FUSE_INIT, i.e. the session is serving. The background mount entry's
    /// wait loop polls it instead of inferring the session's identity from
    /// mount-table presence.
    pub(crate) fn with_session_signal(mut self, signal: Arc<crate::mount::SessionSignal>) -> Self {
        self.session_signal = Some(signal);
        self
    }

    /// The mount ID this session owns, read from the mount table while
    /// FUSE_INIT is handled: the mount exists by then, so the entry at this
    /// mountpoint is this session's. `None` where no mount table identifies
    /// it, which leaves teardown unable to claim any mount.
    fn session_mount_id(&self) -> Option<u64> {
        #[cfg(target_os = "linux")]
        {
            crate::MountHandle::path_mount_id(&self.mountpoint)
        }
        #[cfg(not(target_os = "linux"))]
        {
            None
        }
    }

    pub fn with_staging_controller(mut self, controller: Arc<InstallerStagingController>) -> Self {
        self.staging_controller = Some(controller);
        self
    }

    pub fn with_quiet_timeout_controller(
        mut self,
        controller: Arc<QuietTimeoutController>,
    ) -> Self {
        self.quiet_timeout_controller = Some(controller);
        self
    }

    pub fn with_pending_install_controller(
        mut self,
        controller: Arc<PendingInstallController>,
    ) -> Self {
        self.pending_install_controller = Some(controller);
        self
    }

    pub fn with_post_publish_controller(
        mut self,
        controller: Arc<PostPublishGraceController>,
    ) -> Self {
        self.post_publish_controller = Some(controller);
        self
    }

    /// Attach a best-effort runtime metric delta sink. When set, agent-visible
    /// skill opens and real security/policy decisions emit `runtime_metric`
    /// JSONL deltas. Emission never changes FUSE behavior or errno mapping.
    pub fn with_runtime_metrics(mut self, sink: Arc<RuntimeMetricsSink>) -> Self {
        self.runtime_metrics = Some(sink);
        self
    }

    /// Record one agent-visible skill open (`skill_hit` delta). Best-effort.
    pub(super) fn metric_skill_hit(&self) {
        if let Some(s) = &self.runtime_metrics {
            s.record_skill_hit();
        }
    }

    /// Record a security/policy allow decision (`policy_allow` delta). Best-effort.
    pub(super) fn metric_policy_allow(&self) {
        if let Some(s) = &self.runtime_metrics {
            s.record_policy_allow();
        }
    }

    /// Record a security/policy fallback decision (`policy_fallback` delta). Best-effort.
    pub(super) fn metric_policy_fallback(&self) {
        if let Some(s) = &self.runtime_metrics {
            s.record_policy_fallback();
        }
    }

    /// Record a security/policy denial (`policy_denied` delta). Best-effort.
    pub(super) fn metric_policy_denied(&self) {
        if let Some(s) = &self.runtime_metrics {
            s.record_policy_denied();
        }
    }

    pub fn with_skill_layout(mut self, layout: SkillLayout) -> Self {
        self.skill_layout = layout;
        if let (SkillLayout::Hermes, Some(views)) = (layout, &self.views_config) {
            self.hermes_secondary_only = views.all_assigned_skills();
            if let Some(default) = views.default_view() {
                for name in &default.skills {
                    self.hermes_secondary_only.remove(name);
                }
            }
        }
        self
    }

    /// Enable or disable the directive/compiler transform stage.
    ///
    /// Enabling it detects the runtime [`EnvironmentProfile`] and binds a fresh
    /// [`DirectiveStage`]; disabling it clears the stage. Environment detection
    /// (which probes the command whitelist on `PATH`) therefore happens
    /// **only** when the directive stage is enabled — an adapter-only or fully
    /// raw pipeline never probes the environment. Idempotent — the stage can
    /// never be present twice.
    pub fn with_directive_enabled(mut self, enabled: bool) -> Self {
        let stage = enabled.then(|| DirectiveStage::new(EnvironmentProfile::detect()));
        self.transform_pipeline.set_directive(stage);
        self
    }

    /// Set the opt-in OS adapter as the second transform stage.
    ///
    /// The stage always runs after the directive/compiler stage, preserving
    /// the fixed `directive -> os_adapter` order. Only `SKILL.md` reads flow
    /// through the pipeline, so the adapter never sees other file types. The
    /// stage is pre-compiled (rules already parsed, validated, and specialized
    /// for the resolved target), so no YAML parsing, OS detection, or I/O
    /// occurs on the per-read hot path. Idempotent — the adapter can never be
    /// present twice.
    pub fn with_os_adapter_stage(mut self, stage: OsAdapterStage) -> Self {
        self.transform_pipeline.set_os_adapter(stage);
        self
    }

    /// Ordered transform stage names, for content-free init diagnostics.
    pub(crate) fn transform_stage_names(&self) -> Vec<&'static str> {
        self.transform_pipeline.stage_names()
    }

    /// Parse a FUSE path using this filesystem's layout and in-place mode.
    ///
    /// For [`SkillLayout::Hermes`] the lexical parser cannot tell a
    /// top-level skill (`skill/SKILL.md`) from a category container
    /// (`category/skill/SKILL.md`) — it classifies every non-management
    /// top-level entry as a category. Real Hermes workspaces mix both, so
    /// this wrapper probes the physical source and rewrites a top-level
    /// skill and its descendants back into the flat [`PathType`] variants
    /// (`SkillDir` / `SkillMd` / `Passthrough`) that the flat code paths
    /// already handle, and — in an in-place mount, whose root readdir is the
    /// physical workspace — a top-level entry that is not a directory into
    /// the `HermesMeta` passthrough label. Categorized nested skills are
    /// left untouched.
    pub(super) fn parse_fuse_path(&self, path: &std::path::Path) -> crate::path::PathType {
        use crate::path::PathType;
        let parsed = crate::path::parse_path_with_layout(path, self.in_place, self.skill_layout);
        if self.skill_layout != SkillLayout::Hermes {
            return parsed;
        }
        if self.hermes_has_symlinked_boundary(&parsed) {
            return PathType::Invalid;
        }
        match parsed {
            // A reserved lifecycle name is never ordinary hub content: the
            // S3 contract hides it from lookup and readdir and denies
            // mutation. The flat layout expresses that by classifying the
            // name as a skill-shaped path, so reuse that classification
            // here — otherwise a `.staging`/`.certified` entry would be a
            // category (listed, resolvable) or, as a plain file, an ordinary
            // passthrough that the lifecycle gate does not cover.
            PathType::CategoryDir { category } if is_reserved_lifecycle_name(&category) => {
                PathType::SkillDir {
                    skill_name: category,
                }
            }
            PathType::CategoryDir { category } if self.hermes_is_top_level_skill(&category) => {
                PathType::SkillDir {
                    skill_name: category,
                }
            }
            // A plain *file* directly under an in-place source root
            // (`README.md`, `.gitignore`) is lexically labelled `CategoryDir`
            // even though it is not a directory. The root readdir lists the
            // physical workspace, so leaving it a category made it a phantom
            // entry: listed, while `lookup` answered ENOENT and `stat`, `cat`
            // and `ls -l` all failed. Rewrite it to the top-level passthrough
            // label so lookup/getattr/open/read serve it as an ordinary file;
            // the depth-2 counterpart is the `CategoryPassthrough` rewrite
            // below. Normal mounts keep the virtual `/skills` listing, so a
            // top-level file stays unreachable there, exactly as it is in the
            // flat layout.
            //
            // Reserved lifecycle names are excluded: `.staging`,
            // `.certified`, `.quarantine`, and `.archive` must not become
            // ordinary readable/writable files (the reservation gate and the
            // hidden lookup/readdir contract only cover the skill-shaped
            // path types), so a file with one of those names keeps the
            // category classification and stays unreachable through the
            // mount.
            PathType::CategoryDir { category }
                if self.in_place
                    && !is_reserved_lifecycle_name(&category)
                    && !self.source_base().join(&category).is_dir() =>
            {
                PathType::HermesMeta { name: category }
            }
            PathType::NestedSkillDir {
                category,
                skill_name,
            } if self.hermes_is_top_level_skill(&category)
                || skill_name == crate::security::SKILL_META_DIR =>
            {
                if skill_name == "SKILL.md" {
                    PathType::SkillMd {
                        skill_name: category,
                    }
                } else {
                    PathType::Passthrough {
                        skill_name: category,
                        relative_path: std::path::PathBuf::from(skill_name),
                    }
                }
            }
            PathType::NestedSkillMd {
                category,
                skill_name,
            } if self.hermes_is_top_level_skill(&category)
                || skill_name == crate::security::SKILL_META_DIR =>
            {
                PathType::Passthrough {
                    skill_name: category,
                    relative_path: std::path::Path::new(&skill_name).join("SKILL.md"),
                }
            }
            PathType::NestedPassthrough {
                category,
                skill_name,
                relative_path,
            } if self.hermes_is_top_level_skill(&category)
                || skill_name == crate::security::SKILL_META_DIR =>
            {
                PathType::Passthrough {
                    skill_name: category,
                    relative_path: std::path::Path::new(&skill_name).join(relative_path),
                }
            }
            // A plain *file* directly under a category (e.g.
            // `apple/README.md`) is lexically labelled `NestedSkillDir`
            // even though it is not a directory. Rewrite it to
            // `CategoryPassthrough` so `lookup`/`open`/`read` treat it as an
            // ordinary passthrough file instead of a (broken) skill dir.
            //
            // Non-skill *directories* (`apple/docs`) and their descendants
            // are intentionally NOT reclassified: they stay
            // `NestedSkillDir` / `NestedPassthrough` and are ungated via
            // `resolve_hermes_nested_read`. This keeps brand-new install /
            // staging directories (which have no `SKILL.md` yet) on the
            // nested-skill code path the installer machinery depends on.
            PathType::NestedSkillDir {
                category,
                skill_name,
            } if self.hermes_category_child_is_file(&category, &skill_name) => {
                PathType::CategoryPassthrough {
                    name: category,
                    relative_path: std::path::PathBuf::from(skill_name),
                }
            }
            other => other,
        }
    }

    fn hermes_has_symlinked_boundary(&self, path_type: &crate::path::PathType) -> bool {
        use crate::path::PathType;

        let (category, nested) = match path_type {
            PathType::CategoryDir { category } => (category, None),
            PathType::NestedSkillDir {
                category,
                skill_name,
            }
            | PathType::NestedSkillMd {
                category,
                skill_name,
            }
            | PathType::NestedPassthrough {
                category,
                skill_name,
                ..
            } => (category, Some(skill_name)),
            _ => return false,
        };

        let category_path = self.source_base().join(category);
        if std::fs::symlink_metadata(&category_path)
            .is_ok_and(|metadata| metadata.file_type().is_symlink())
        {
            return true;
        }

        // A second Hermes component is structural only below a category.
        // Below a real top-level Skill it is ordinary passthrough content,
        // whose existing same-Skill symlink policy remains unchanged.
        if self.hermes_is_top_level_skill(category) {
            return false;
        }

        nested.is_some_and(|name| {
            std::fs::symlink_metadata(category_path.join(name))
                .is_ok_and(|metadata| metadata.file_type().is_symlink())
        })
    }

    fn virtual_file_attr(&self, size: u64) -> FileAttr {
        let now = SystemTime::now();
        FileAttr {
            ino: 0,
            size,
            blocks: size.div_ceil(512),
            atime: now,
            mtime: now,
            ctime: now,
            crtime: now,
            kind: FileType::RegularFile,
            perm: 0o444,
            nlink: 1,
            uid: unsafe { libc::getuid() },
            gid: unsafe { libc::getgid() },
            rdev: 0,
            flags: 0,
            blksize: 512,
        }
    }

    fn dir_attr(&self) -> FileAttr {
        let now = SystemTime::now();
        FileAttr {
            ino: 0,
            size: 0,
            blocks: 0,
            atime: now,
            mtime: now,
            ctime: now,
            crtime: now,
            kind: FileType::Directory,
            perm: 0o755,
            nlink: 2,
            uid: unsafe { libc::getuid() },
            gid: unsafe { libc::getgid() },
            rdev: 0,
            flags: 0,
            blksize: 512,
        }
    }

    /// Emit a WARN log when a write operation is rejected on the read-only mount.
    fn ro_warn(&self, op: &str, path_hint: &str) {
        let mountpoint = self.mountpoint.display().to_string();
        warn!(
            op,
            path = path_hint,
            mountpoint,
            "SkillFS is read-only while mounted — write op rejected. \
             To install or modify skills, unmount first:\n  \
             fusermount3 -u '{mountpoint}'\n  \
             or press Ctrl-C / send SIGTERM to the skillfs process."
        );
    }
}

impl Filesystem for SkillFs {
    /// The kernel delivers FUSE_INIT as soon as this session serves the
    /// mountpoint — the authoritative per-session readiness signal. The
    /// background mount entry's wait loop polls it rather than inferring
    /// this session's identity from mount-table presence, which a stale
    /// mount on the same mountpoint (or a session that completed before
    /// the first probe) makes ambiguous.
    fn init(
        &mut self,
        _req: &Request<'_>,
        _config: &mut fuser::KernelConfig,
    ) -> Result<(), std::os::raw::c_int> {
        let mount_id = self.session_mount_id();
        if let (Some(observe), Some(id)) = (self.mounted_listing_observer.take(), mount_id) {
            observe(id, self.listed_skill_names(false));
        }
        if let Some(signal) = &self.session_signal {
            signal.mark_ready(mount_id);
        }
        Ok(())
    }

    fn forget(&mut self, _req: &Request, ino: u64, nlookup: u64) {
        self.inodes.forget(ino, nlookup);
    }

    fn batch_forget(&mut self, _req: &Request, nodes: &[fuser::fuse_forget_one]) {
        let items: Vec<(u64, u64)> = nodes.iter().map(|n| (n.nodeid, n.nlookup)).collect();
        self.inodes.batch_forget(&items);
    }

    fn lookup(&mut self, _req: &Request, parent: u64, name: &std::ffi::OsStr, reply: ReplyEntry) {
        self.lookup_impl(_req, parent, name, reply)
    }

    fn getattr(&mut self, _req: &Request, ino: u64, fh: Option<u64>, reply: ReplyAttr) {
        self.getattr_impl(_req, ino, fh, reply)
    }

    fn read(
        &mut self,
        req: &Request,
        ino: u64,
        fh: u64,
        offset: i64,
        size: u32,
        _flags: i32,
        _lock_owner: Option<u64>,
        reply: ReplyData,
    ) {
        self.read_impl(req, ino, fh, offset, size, _flags, _lock_owner, reply)
    }

    fn open(&mut self, req: &Request, ino: u64, flags: i32, reply: ReplyOpen) {
        self.open_impl(req, ino, flags, reply)
    }

    fn release(
        &mut self,
        _req: &Request,
        _ino: u64,
        fh: u64,
        _flags: i32,
        _lock_owner: Option<u64>,
        _flush: bool,
        reply: ReplyEmpty,
    ) {
        self.release_impl(_req, _ino, fh, _flags, _lock_owner, _flush, reply)
    }

    fn flush(&mut self, _req: &Request, _ino: u64, fh: u64, _lock_owner: u64, reply: ReplyEmpty) {
        self.flush_impl(_req, _ino, fh, _lock_owner, reply)
    }

    fn fsync(&mut self, _req: &Request, _ino: u64, fh: u64, datasync: bool, reply: ReplyEmpty) {
        self.fsync_impl(_req, _ino, fh, datasync, reply)
    }

    fn opendir(&mut self, _req: &Request, ino: u64, _flags: i32, reply: ReplyOpen) {
        self.opendir_impl(_req, ino, _flags, reply)
    }

    fn readdir(&mut self, _req: &Request, ino: u64, fh: u64, offset: i64, reply: ReplyDirectory) {
        self.readdir_impl(_req, ino, fh, offset, reply)
    }

    fn releasedir(&mut self, _req: &Request, ino: u64, fh: u64, _flags: i32, reply: ReplyEmpty) {
        self.releasedir_impl(_req, ino, fh, _flags, reply)
    }

    // -----------------------------------------------------------------------
    // Write operations — passthrough to physical filesystem.
    // Only readdir is virtualized; all other I/O goes to the underlying
    // directory via source_base() (which uses /proc/self/fd/{n} in in-place
    // mode to bypass the FUSE layer).
    // -----------------------------------------------------------------------

    fn write(
        &mut self,
        req: &Request,
        ino: u64,
        fh: u64,
        offset: i64,
        data: &[u8],
        _write_flags: u32,
        _flags: i32,
        _lock_owner: Option<u64>,
        reply: fuser::ReplyWrite,
    ) {
        if let Some(err) = self.package_errno(ino, None, libc::EROFS) {
            return reply.error(err);
        }
        self.write_impl(
            req,
            ino,
            fh,
            offset,
            data,
            _write_flags,
            _flags,
            _lock_owner,
            reply,
        )
    }

    fn create(
        &mut self,
        req: &Request,
        parent: u64,
        name: &std::ffi::OsStr,
        mode: u32,
        umask: u32,
        flags: i32,
        reply: fuser::ReplyCreate,
    ) {
        if let Some(err) = self.package_mutation(req, SkillEventKind::Create, &[(parent, name)]) {
            return reply.error(err);
        }
        self.create_impl(req, parent, name, mode, umask, flags, reply)
    }

    fn mkdir(
        &mut self,
        req: &Request,
        parent: u64,
        name: &std::ffi::OsStr,
        mode: u32,
        umask: u32,
        reply: ReplyEntry,
    ) {
        if let Some(err) = self.package_mutation(req, SkillEventKind::Create, &[(parent, name)]) {
            return reply.error(err);
        }
        self.mkdir_impl(req, parent, name, mode, umask, reply)
    }

    fn mknod(
        &mut self,
        req: &Request,
        parent: u64,
        name: &std::ffi::OsStr,
        mode: u32,
        umask: u32,
        _rdev: u32,
        reply: ReplyEntry,
    ) {
        if let Some(err) = self.package_mutation(req, SkillEventKind::Create, &[(parent, name)]) {
            return reply.error(err);
        }
        self.mknod_impl(req, parent, name, mode, umask, _rdev, reply)
    }

    fn unlink(&mut self, req: &Request, parent: u64, name: &std::ffi::OsStr, reply: ReplyEmpty) {
        if let Some(err) = self.package_mutation(req, SkillEventKind::Delete, &[(parent, name)]) {
            return reply.error(err);
        }
        self.unlink_impl(req, parent, name, reply)
    }

    fn rmdir(&mut self, req: &Request, parent: u64, name: &std::ffi::OsStr, reply: ReplyEmpty) {
        if let Some(err) = self.package_mutation(req, SkillEventKind::Delete, &[(parent, name)]) {
            return reply.error(err);
        }
        self.rmdir_impl(req, parent, name, reply)
    }

    fn rename(
        &mut self,
        req: &Request,
        parent: u64,
        name: &std::ffi::OsStr,
        newparent: u64,
        newname: &std::ffi::OsStr,
        flags: u32,
        reply: ReplyEmpty,
    ) {
        if let Some(err) = self.package_mutation(
            req,
            SkillEventKind::Rename,
            &[(parent, name), (newparent, newname)],
        ) {
            return reply.error(err);
        }
        self.rename_impl(req, parent, name, newparent, newname, flags, reply)
    }

    fn setattr(
        &mut self,
        req: &Request,
        ino: u64,
        mode: Option<u32>,
        uid: Option<u32>,
        gid: Option<u32>,
        size: Option<u64>,
        atime: Option<fuser::TimeOrNow>,
        mtime: Option<fuser::TimeOrNow>,
        _ctime: Option<std::time::SystemTime>,
        _fh: Option<u64>,
        _crtime: Option<std::time::SystemTime>,
        _chgtime: Option<std::time::SystemTime>,
        _bkuptime: Option<std::time::SystemTime>,
        _flags: Option<u32>,
        reply: ReplyAttr,
    ) {
        if let Some(err) = self.package_errno(ino, None, libc::EROFS) {
            return reply.error(err);
        }
        self.setattr_impl(
            req, ino, mode, uid, gid, size, atime, mtime, _ctime, _fh, _crtime, _chgtime,
            _bkuptime, _flags, reply,
        )
    }

    fn readlink(&mut self, req: &Request, ino: u64, reply: ReplyData) {
        self.readlink_impl(req, ino, reply)
    }

    fn symlink(
        &mut self,
        req: &Request,
        parent: u64,
        link_name: &std::ffi::OsStr,
        target: &std::path::Path,
        reply: ReplyEntry,
    ) {
        if let Some(err) =
            self.package_mutation(req, SkillEventKind::SymlinkAttempt, &[(parent, link_name)])
        {
            return reply.error(err);
        }
        self.symlink_impl(req, parent, link_name, target, reply)
    }

    fn link(
        &mut self,
        req: &Request,
        ino: u64,
        newparent: u64,
        newname: &std::ffi::OsStr,
        reply: ReplyEntry,
    ) {
        if let Some(err) = self.package_mutation(
            req,
            SkillEventKind::HardlinkAttempt,
            &[(newparent, newname)],
        ) {
            return reply.error(err);
        }
        if let Some(err) = self.package_errno(ino, None, libc::EROFS) {
            return reply.error(err);
        }
        self.link_impl(req, ino, newparent, newname, reply)
    }

    fn statfs(&mut self, _req: &Request, _ino: u64, reply: ReplyStatfs) {
        self.statfs_impl(_req, _ino, reply)
    }

    fn access(&mut self, req: &Request, ino: u64, mask: i32, reply: ReplyEmpty) {
        self.access_impl(req, ino, mask, reply)
    }

    fn fsyncdir(&mut self, _req: &Request, ino: u64, fh: u64, datasync: bool, reply: ReplyEmpty) {
        self.fsyncdir_impl(_req, ino, fh, datasync, reply)
    }

    // -----------------------------------------------------------------------
    // Extended attributes (Package T3 — minimal Linux passthrough)
    //
    // Only the `user.*` namespace is accepted for ordinary passthrough leaves
    // under a skill. `security.*`, `trusted.*`, `system.*`, and any unknown
    // namespace are rejected up-front with `EOPNOTSUPP` so SkillFS does not
    // become a back door for namespace categories whose policy lives in the
    // kernel/LSM and not in this filesystem.
    //
    // Virtual paths (root, `/skills`, skill dirs, compiled `SKILL.md`,
    // `skill-discover/SKILL.md`, and the lifecycle reserved roots) do not
    // persist xattrs. They return `EOPNOTSUPP` for every xattr surface so
    // callers see a deterministic, non-leaking answer regardless of whether
    // a physical backing path happens to exist.
    //
    // `.skill-meta/**` mutations route through the existing
    // `SkillMetaProtectionPolicy` gate via `enforce_skill_meta`, which emits a
    // `PolicyDenied` event and surfaces `EACCES`. Reads/list under
    // `.skill-meta/**` follow physical errno so administrators can still
    // inspect metadata xattrs through the mount.
    //
    // Physical passthrough goes through the no-follow xattr syscalls
    // (`lgetxattr` / `lsetxattr` / `llistxattr` / `lremovexattr`) to match
    // the `symlink_metadata`-based lookup/getattr behavior introduced in
    // Package I — a symlink leaf operates on the symlink's own xattrs rather
    // than silently following to the target.
    // -----------------------------------------------------------------------

    fn getxattr(
        &mut self,
        req: &Request,
        ino: u64,
        name: &std::ffi::OsStr,
        size: u32,
        reply: ReplyXattr,
    ) {
        if let Some(err) = self.package_errno(ino, None, libc::EOPNOTSUPP) {
            return reply.error(err);
        }
        self.getxattr_impl(req, ino, name, size, reply)
    }

    fn listxattr(&mut self, req: &Request, ino: u64, size: u32, reply: ReplyXattr) {
        if let Some(err) = self.package_errno(ino, None, libc::EOPNOTSUPP) {
            return reply.error(err);
        }
        self.listxattr_impl(req, ino, size, reply)
    }

    fn setxattr(
        &mut self,
        req: &Request,
        ino: u64,
        name: &std::ffi::OsStr,
        value: &[u8],
        flags: i32,
        _position: u32,
        reply: ReplyEmpty,
    ) {
        if let Some(err) = self.package_errno(ino, None, libc::EROFS) {
            return reply.error(err);
        }
        self.setxattr_impl(req, ino, name, value, flags, _position, reply)
    }

    fn removexattr(&mut self, req: &Request, ino: u64, name: &std::ffi::OsStr, reply: ReplyEmpty) {
        if let Some(err) = self.package_errno(ino, None, libc::EROFS) {
            return reply.error(err);
        }
        self.removexattr_impl(req, ino, name, reply)
    }
}

#[cfg(test)]
mod hermes_skill_meta_parse_tests {
    use std::path::{Path, PathBuf};
    use std::sync::Arc;

    use parking_lot::RwLock;
    use skillfs_core::store::SkillStore;

    use super::SkillFs;
    use crate::path::{PathType, SkillLayout};

    #[test]
    fn hermes_parse_fuse_path_keeps_skill_meta_protected_without_skill_md() {
        let source = tempfile::tempdir().unwrap();
        std::fs::write(source.path().join(".bundled_manifest"), "{}").unwrap();
        let skill_dir = source.path().join("my-skill");
        std::fs::create_dir_all(skill_dir.join(".skill-meta")).unwrap();
        std::fs::write(skill_dir.join(".skill-meta/activation.json"), "{}").unwrap();
        // Deliberately omit `my-skill/SKILL.md` (simulating `mv SKILL.md SKILL.md.bak`).

        let fs = SkillFs::new(
            source.path().join("mount"),
            source.path().to_path_buf(),
            Arc::new(RwLock::new(SkillStore::new())),
            true,
        )
        .with_skill_layout(SkillLayout::Hermes);

        assert_eq!(
            fs.parse_fuse_path(Path::new("/my-skill/.skill-meta")),
            PathType::Passthrough {
                skill_name: "my-skill".to_string(),
                relative_path: PathBuf::from(".skill-meta"),
            }
        );
        assert_eq!(
            fs.parse_fuse_path(Path::new("/my-skill/.skill-meta/activation.json")),
            PathType::Passthrough {
                skill_name: "my-skill".to_string(),
                relative_path: PathBuf::from(".skill-meta/activation.json"),
            }
        );
        assert_eq!(
            fs.parse_fuse_path(Path::new("/my-skill/.skill-meta/SKILL.md")),
            PathType::Passthrough {
                skill_name: "my-skill".to_string(),
                relative_path: PathBuf::from(".skill-meta/SKILL.md"),
            }
        );
    }
}
