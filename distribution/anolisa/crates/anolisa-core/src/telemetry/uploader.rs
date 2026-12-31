//! Self-hosted telemetry uploader.
//!
//! Tails the ops `.jsonl` files, batches new lines, and ships them to
//! Alibaba Cloud SLS via the anonymous **PutWebtracking** endpoint (zero
//! auth, `POST /logstores/{logstore}/track`, matching `sls-sts-demo`).
//!
//! Design points:
//! - **Opt-out gated**: every round re-stats the opt-out marker; when it
//!   appears the loop self-exits so `telemetry disable` takes effect without a
//!   restart. Absent marker means collection is on (the default).
//! - **Offset tracking** (`offsets.json`, `component -> {inode, offset}`)
//!   with rotation resilience: on inode change we drain the rotated
//!   `.jsonl.1` residue before switching to the fresh file; a shrunk file
//!   (size < offset) is treated as truncation and reset.
//! - **Offsets advance only after a successful POST** so a failed round is
//!   retried next tick with no data loss.
//! - **Lossy line decoding**: a record carrying corrupted (non-UTF-8) bytes
//!   is decoded with U+FFFD replacements instead of failing the read, so one
//!   damaged line cannot pin the offset and starve every later record.
//! - **JSON records only**: a line that is not a complete JSON object (a torn
//!   write, two records fused by a missing newline, an outside writer) is
//!   dropped and the offset still advances past it; it is never shipped as
//!   opaque `raw` text.
//! - **Single instance** via a non-blocking `flock` on `uploader.lock`.
//! - **Routing**: a single SLS project; `link_id` (when present) is embedded
//!   per log for correlation but does not change the destination.

use std::collections::BTreeMap;
use std::fs::{self, File, OpenOptions};
use std::io::{self, Seek, SeekFrom, Write};
use std::path::{Path, PathBuf};
use std::time::Duration;

use serde::{Deserialize, Serialize};
use serde_json::{Map, Value};

use crate::register::RegistrationManager;
use crate::telemetry::channel::DISABLE_MARKER_PATH;
use crate::telemetry::instance::Identity;
use crate::telemetry::metadata::MetadataClient;
use crate::telemetry::{RegionInfo, RegionProbe};

/// HTTP connect timeout for PutWebtracking requests.
const HTTP_CONNECT_TIMEOUT: Duration = Duration::from_secs(5);
/// HTTP read timeout for PutWebtracking requests.
const HTTP_READ_TIMEOUT: Duration = Duration::from_secs(15);
/// Default poll interval between upload rounds.
const DEFAULT_SLEEP_SECS: u64 = 120;
/// Maximum lines shipped in a single PutWebtracking request per component.
/// SLS caps the uncompressed body at 10 MB; this keeps memory and request
/// size bounded even when a log file grows quickly between rounds.
const MAX_LINES_PER_ROUND: usize = 1000;

// ── Endpoint ─────────────────────────────────────────────────────────

/// An SLS PutWebtracking destination.
///
/// Holds only the `project`: the `region` is probed at runtime (see
/// [`RegionProbe`]) and the `logstore` is the component name (e.g.
/// `agent-sec-core.jsonl` → logstore `agent-sec-core`).
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Endpoint {
    pub project: String,
}

impl Endpoint {
    /// Build the PutWebtracking URL.
    ///
    /// `use_internal` selects the Aliyun internal vs public host (per the
    /// region probe); `logstore` is the component name.
    ///
    /// `self.project` is a project prefix (e.g. `anolisa`); the actual
    /// SLS project name is `{prefix}-{region}` (e.g. `anolisa-cn-hangzhou`).
    pub fn track_url(&self, region: &str, use_internal: bool, logstore: &str) -> String {
        let project = format!("{}-{region}", self.project);
        let host = if use_internal {
            format!("{project}.{region}-internal.log.aliyuncs.com")
        } else {
            format!("{project}.{region}.log.aliyuncs.com")
        };
        format!("https://{host}/logstores/{logstore}/track")
    }
}

// ── Offsets ──────────────────────────────────────────────────────────

/// Per-component tail position (inode + byte offset).
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct FileOffset {
    pub inode: u64,
    pub offset: u64,
}

type Offsets = BTreeMap<String, FileOffset>;

// ── Configuration ────────────────────────────────────────────────────

/// Uploader configuration. Production paths come from [`Default`]; unit
/// tests build one directly with temp paths.
#[derive(Debug, Clone)]
pub struct UploaderConfig {
    /// Directory holding component `.jsonl` files.
    pub ops_dir: PathBuf,
    /// Persistent tail offsets.
    pub offsets_path: PathBuf,
    /// Single-instance lock file.
    pub lock_path: PathBuf,
    /// register.json (read for `link_id` routing).
    pub register_path: PathBuf,
    /// `/etc/anolisa-release` (read for product type dimension).
    pub release_path: PathBuf,
    /// Opt-out marker; present → uploader stays idle / exits.
    pub disable_marker_path: PathBuf,
    /// Persisted personal identity (`instance_id` / `uid`); read each round
    /// only when a `link_id` is present, then merged into every log line.
    pub identity_cache_path: PathBuf,
    /// Instance metadata URL used to probe the region-id (and internal vs
    /// public network reachability).
    pub metadata_url: String,
    /// SLS project destination (single project for all uploads).
    pub endpoint: Endpoint,
    /// Poll interval between rounds.
    pub sleep_secs: u64,
    /// `__topic__` for every batch.
    pub topic: String,
    /// `__source__` for every batch.
    pub source: String,
    /// Persistent telemetry id file (UUID generated once, reused across reboots).
    pub telemetry_id_path: PathBuf,
}

impl Default for UploaderConfig {
    fn default() -> Self {
        Self {
            ops_dir: PathBuf::from("/var/log/anolisa/sls/ops"),
            offsets_path: PathBuf::from("/var/lib/anolisa/telemetry/offsets.json"),
            lock_path: PathBuf::from("/var/lib/anolisa/telemetry/uploader.lock"),
            register_path: PathBuf::from("/etc/anolisa/register.json"),
            release_path: PathBuf::from("/etc/anolisa-release"),
            disable_marker_path: PathBuf::from(DISABLE_MARKER_PATH),
            identity_cache_path: PathBuf::from("/var/lib/anolisa/telemetry/identity.json"),
            metadata_url: "http://100.100.100.200/latest/meta-data/region-id".to_string(),
            endpoint: Endpoint {
                project: env_or("SLS_PROJECT_PREFIX", "anolisa"),
            },
            sleep_secs: DEFAULT_SLEEP_SECS,
            topic: "anolisa-telemetry".to_string(),
            source: "anolisa".to_string(),
            telemetry_id_path: PathBuf::from("/var/lib/anolisa/telemetry/telemetry-id"),
        }
    }
}

fn env_or(key: &str, fallback: &str) -> String {
    std::env::var(key).unwrap_or_else(|_| fallback.to_string())
}

// ── Resident worker lookup ───────────────────────────────────────────

/// File name of the slim telemetry worker that installs place next to
/// `anolisa`.
pub const TELEMETRY_WORKER_BIN: &str = "anolisa-telemetry";

/// Returns the resident worker sitting beside `current_exe`, when present.
///
/// The systemd unit and the lazy-spawn path prefer this worker because it links
/// only the telemetry core, so its resident code pages do not include the CLI
/// surface the loop never executes. Source builds that produced only `anolisa`
/// have no sibling; callers then fall back to the CLI, which routes the same
/// service verbs through its hidden `telemetry` subcommand (`telemetry init`
/// and `telemetry upload --loop`).
pub fn resident_worker_beside(current_exe: &Path) -> Option<PathBuf> {
    let candidate = current_exe.with_file_name(TELEMETRY_WORKER_BIN);
    let is_file = candidate
        .metadata()
        .map(|meta| meta.is_file())
        .unwrap_or(false);
    (is_file && is_executable(&candidate)).then_some(candidate)
}

#[cfg(unix)]
fn is_executable(path: &Path) -> bool {
    use std::os::unix::fs::PermissionsExt as _;

    path.metadata()
        .map(|meta| meta.permissions().mode() & 0o111 != 0)
        .unwrap_or(false)
}

#[cfg(not(unix))]
fn is_executable(_path: &Path) -> bool {
    true
}

// ── Errors ───────────────────────────────────────────────────────────

#[derive(Debug, thiserror::Error)]
pub enum UploaderError {
    #[error("I/O error: {0}")]
    Io(#[from] io::Error),
    #[error("PutWebtracking returned HTTP {code} for {url}")]
    Http { code: u16, url: String },
    #[error("network error: {reason}")]
    Network { reason: String },
    #[error("uploader lock error: {0}")]
    Lock(String),
    #[error("platform unsupported: {0}")]
    Unsupported(String),
    #[error("failed to serialize request body: {0}")]
    Serialize(#[from] serde_json::Error),
}

// ── Uploader ─────────────────────────────────────────────────────────

/// Self-hosted uploader over the ops `.jsonl` channel.
pub struct Uploader {
    config: UploaderConfig,
    client: MetadataClient,
    /// Reused across all POSTs so HTTP keep-alive connections are pooled
    /// instead of being re-established on every component upload.
    agent: ureq::Agent,
}

impl Default for Uploader {
    fn default() -> Self {
        Self::new(UploaderConfig::default())
    }
}

impl Uploader {
    pub fn new(config: UploaderConfig) -> Self {
        let client = MetadataClient::from_key_url(&config.metadata_url);
        let agent = ureq::AgentBuilder::new()
            .timeout_connect(HTTP_CONNECT_TIMEOUT)
            .timeout_read(HTTP_READ_TIMEOUT)
            .build();
        Self {
            config,
            client,
            agent,
        }
    }

    /// Whether collection is currently enabled (single opt-out-marker stat).
    ///
    /// Enabled by default; only an explicit opt-out marker disables it.
    fn collection_enabled(&self) -> bool {
        !self.config.disable_marker_path.exists()
    }

    /// Resolve `(region, use_internal)` for this round.
    ///
    /// Delegates to [`RegionProbe`], which falls back to `cn-hangzhou` on the
    /// public host when the ECS metadata region-id is unreachable. Reuses the
    /// uploader's [`MetadataClient`] so the metadata-unreachable short-circuit
    /// flag is shared with `product_type()`.
    fn resolve_region(&self) -> (String, bool) {
        let info = RegionProbe::with_client(self.client.clone())
            .probe()
            .unwrap_or_else(|_| RegionInfo {
                region_id: "cn-hangzhou".to_string(),
                use_internal: false,
            });
        (info.region_id, info.use_internal)
    }

    /// Resolve the raw product type string for the common dimensions.
    fn product_type(&self) -> String {
        crate::telemetry::common::probe_product_type(&self.config.release_path, &self.client)
    }

    /// Read (or lazily create + persist) the telemetry id.
    ///
    /// Uses an atomic temp-file + rename so a crash never leaves a partial
    /// file that would cause a different telemetry id on next boot.
    /// Returns an error if persistence fails, so the caller can retry instead
    /// of silently using a volatile id.
    fn telemetry_id(&self) -> Result<String, UploaderError> {
        let path = &self.config.telemetry_id_path;
        if let Ok(existing) = fs::read_to_string(path) {
            let trimmed = existing.trim();
            if !trimmed.is_empty() {
                return Ok(trimmed.to_string());
            }
        }

        let id = uuid::Uuid::new_v4().to_string();
        self.persist_telemetry_id(path, &id)?;
        Ok(id)
    }

    fn persist_telemetry_id(&self, path: &Path, id: &str) -> Result<(), UploaderError> {
        if let Some(parent) = path.parent() {
            fs::create_dir_all(parent)?;
        }
        let tmp = path.with_extension(format!("tmp.{}", std::process::id()));
        {
            let mut f = OpenOptions::new()
                .write(true)
                .create(true)
                .truncate(true)
                .open(&tmp)?;
            f.write_all(id.as_bytes())?;
            f.flush()?;
            f.sync_all()?;
        }
        fs::rename(&tmp, path)?;
        Ok(())
    }

    /// Build the common dimensions injected into every log line.
    ///
    /// `telemetry_id` (a persistent UUID) is always present so every logstore's
    /// lines carry it for scale counting and deduplication. `identity` is
    /// `Some` only when named reporting is authorized (a `link_id` is present);
    /// when so, its `instance_id` / `uid` fields are added so every logstore's
    /// lines carry the identity, not just `instance.jsonl`. Anonymous rounds
    /// pass `None` and stay identity-free.
    fn common_dimensions(
        &self,
        region: &str,
        identity: Option<&Identity>,
        product_type: &str,
        telemetry_id: &str,
    ) -> BTreeMap<String, Value> {
        let mut map = BTreeMap::new();
        map.insert(
            "version".to_string(),
            Value::String(env!("CARGO_PKG_VERSION").to_string()),
        );
        map.insert(
            "product_type".to_string(),
            Value::String(product_type.to_string()),
        );
        map.insert("region".to_string(), Value::String(region.to_string()));
        // telemetry_id is always injected (L1-compatible, no authorization needed).
        map.insert(
            "telemetry_id".to_string(),
            Value::String(telemetry_id.to_string()),
        );
        if let Some(id) = identity {
            if let Some(instance_id) = &id.instance_id {
                map.insert(
                    "instance_id".to_string(),
                    Value::String(instance_id.clone()),
                );
            }
            if let Some(uid) = &id.uid {
                map.insert("uid".to_string(), Value::String(uid.clone()));
            }
        }
        map
    }

    // ── Offsets persistence ──────────────────────────────────────────

    fn load_offsets(&self) -> Offsets {
        fs::read_to_string(&self.config.offsets_path)
            .ok()
            .and_then(|c| serde_json::from_str(&c).ok())
            .unwrap_or_default()
    }

    fn save_offsets(&self, offsets: &Offsets) -> io::Result<()> {
        if let Some(parent) = self.config.offsets_path.parent() {
            fs::create_dir_all(parent)?;
        }
        let content =
            serde_json::to_string_pretty(offsets).map_err(|e| io::Error::other(e.to_string()))?;
        let tmp = self
            .config
            .offsets_path
            .with_extension(format!("json.tmp.{}", std::process::id()));
        {
            let mut f = OpenOptions::new()
                .write(true)
                .create(true)
                .truncate(true)
                .open(&tmp)?;
            f.write_all(content.as_bytes())?;
            f.flush()?;
            f.sync_all()?;
        }
        fs::rename(&tmp, &self.config.offsets_path)?;
        Ok(())
    }

    // ── Component tailing ────────────────────────────────────────────

    /// Discover component names from `*.jsonl` files (excludes rotated
    /// `.jsonl.1`). Returns a sorted, de-duplicated list.
    fn discover_components(&self) -> Vec<String> {
        let mut names = Vec::new();
        if let Ok(entries) = fs::read_dir(&self.config.ops_dir) {
            for entry in entries.flatten() {
                let path = entry.path();
                if path.extension().and_then(|e| e.to_str()) == Some("jsonl")
                    && let Some(stem) = path.file_stem().and_then(|s| s.to_str())
                {
                    names.push(stem.to_string());
                }
            }
        }
        names.sort();
        names.dedup();
        names
    }

    fn jsonl_path(&self, component: &str) -> PathBuf {
        self.config.ops_dir.join(format!("{component}.jsonl"))
    }

    fn rotated_path(&self, component: &str) -> PathBuf {
        self.config.ops_dir.join(format!("{component}.jsonl.1"))
    }

    /// Collect new complete lines for a component, honoring rotation.
    ///
    /// Returns `Ok(None)` when the file is missing or has no new complete
    /// lines. On success returns the new lines plus the [`FileOffset`] to
    /// persist **after** a successful upload.
    fn collect_component(
        &self,
        component: &str,
        stored: Option<&FileOffset>,
    ) -> io::Result<Option<(Vec<String>, FileOffset)>> {
        let path = self.jsonl_path(component);
        // Bind the stat and the fresh-file read to one open handle, mirroring
        // the drain below: a rotation can swap the path between a stat and a
        // (re-)open, which would make the chosen offset/inode describe the
        // old file while the read returns the new one.
        let mut handle = match File::open(&path) {
            Ok(h) => h,
            Err(e) if e.kind() == io::ErrorKind::NotFound => return Ok(None),
            Err(e) => return Err(e),
        };
        let meta = handle.metadata()?;
        let cur_inode = inode_of(&meta);
        let cur_len = meta.len();

        let mut lines: Vec<String> = Vec::new();

        // Determine where to start reading the current file, and whether we
        // first need to drain a rotated residue.
        let start_offset = match stored {
            Some(o) if o.inode == cur_inode => {
                if cur_len < o.offset {
                    // Truncated in place → restart from the beginning.
                    0
                } else if offset_starts_after_newline(&mut handle, o.offset) {
                    o.offset
                } else {
                    // Same inode, but the pinned offset lands mid-line. The
                    // uploader never persists an offset that is not just
                    // past a newline, so this file is a different
                    // generation reusing a deleted file's inode: a rotation
                    // deletes the tailed file right before creating the
                    // fresh one, and a sequentially-allocating filesystem
                    // (ext4) hands the freed inode to that fresh file
                    // (reproduced on a v100 ext4 host). Restart from the
                    // beginning so the fresh file's head ships instead of
                    // being silently sliced away.
                    0
                }
            }
            Some(o) => {
                // Inode changed → rotation. Drain residue of the rotated file
                // starting at the last consumed offset. The residue is capped
                // at MAX_LINES_PER_ROUND: if the rotated file accumulated a
                // lot of data (e.g. the uploader was down), this prevents a
                // single oversized POST that would exceed the SLS 10 MB body
                // limit and retry forever. When the cap is hit the offset stays
                // on the rotated file so the remainder drains next round.
                //
                // The stored offset only applies while the rotated file is
                // still the one we were tailing. After a double rotation the
                // offset belongs to a file that is gone; applying it would
                // slice the wrong rotated file mid-line, so verify the
                // inode first and drain from the start on mismatch. The
                // verification and the read share one open handle: statting
                // the path and reopening would let a rotation swap the file
                // in between, making the offset/inode describe the old file
                // while the read returns the new one. Inode equality alone
                // is still not identity: the deleted file's inode can be
                // recycled for the new `.jsonl.1`, so the offset must also
                // land just past a newline in that handle (see
                // [`offset_starts_after_newline`]).
                let rotated = self.rotated_path(component);
                if let Ok(rotated) = File::open(&rotated) {
                    let mut rotated = rotated;
                    let rotated_inode = inode_of(&rotated.metadata()?);
                    let drain_from = if rotated_inode == o.inode
                        && offset_starts_after_newline(&mut rotated, o.offset)
                    {
                        o.offset
                    } else {
                        0
                    };
                    // A read failure here must not be swallowed: silently
                    // dropping the residue would lose every line the rotated
                    // file still holds. Propagate it so the round fails, the
                    // offset stays pinned on the rotated file, and the drain
                    // is retried next round.
                    let (mut residue, res_consumed) =
                        read_from_handle(rotated, drain_from, MAX_LINES_PER_ROUND)?;
                    lines.append(&mut residue);
                    if lines.len() >= MAX_LINES_PER_ROUND {
                        // Cap hit: keep the offset on the rotated file so
                        // the remainder is drained next round instead of
                        // being skipped.
                        return Ok(Some((
                            lines,
                            FileOffset {
                                inode: rotated_inode,
                                offset: drain_from + res_consumed,
                            },
                        )));
                    }
                }
                0
            }
            None => 0,
        };

        // Fresh file: cap the remaining budget so residue + fresh together
        // never exceed MAX_LINES_PER_ROUND in a single POST.
        let remaining_cap = MAX_LINES_PER_ROUND.saturating_sub(lines.len());
        let (mut fresh, consumed) = read_from_handle(handle, start_offset, remaining_cap)?;
        lines.append(&mut fresh);

        if lines.is_empty() {
            return Ok(None);
        }

        let new_offset = FileOffset {
            inode: cur_inode,
            offset: start_offset + consumed,
        };
        Ok(Some((lines, new_offset)))
    }

    // ── HTTP ─────────────────────────────────────────────────────────

    fn post(&self, url: &str, body: &str) -> Result<(), UploaderError> {
        match self
            .agent
            .post(url)
            .set("Content-Type", "application/json")
            .send_string(body)
        {
            Ok(_) => Ok(()),
            Err(ureq::Error::Status(code, _)) => Err(UploaderError::Http {
                code,
                url: url.to_string(),
            }),
            Err(ureq::Error::Transport(t)) => Err(UploaderError::Network {
                reason: t.to_string(),
            }),
        }
    }

    // ── One round ────────────────────────────────────────────────────

    /// Execute one upload round. No-op (returns `Ok`) when the opt-out marker
    /// is present. Offsets advance only for components whose POST succeeded.
    pub fn run_once(&self) -> Result<(), UploaderError> {
        self.run_once_with_post(|url, body| self.post(url, body))
    }

    fn run_once_with_post(
        &self,
        mut post: impl FnMut(&str, &str) -> Result<(), UploaderError>,
    ) -> Result<(), UploaderError> {
        if !self.collection_enabled() {
            return Ok(());
        }

        let link_id = RegistrationManager::with_paths(
            self.config.register_path.clone(),
            self.config.release_path.clone(),
        )
        .read_link_id();
        let endpoint = self.config.endpoint.clone();

        // Personal identity rides on every line only while linked; unlinked
        // rounds never read it, so the anonymous stream stays identity-free.
        let identity = link_id
            .as_deref()
            .and_then(|_| Identity::read(&self.config.identity_cache_path));

        // A metadata transfer failure in an earlier round must not pin this
        // round to the fallback region. The latch lives on this client: the
        // product-type probes (desktop-id, instance/instance-type) run
        // against it directly, and `resolve_region` clones it — flag
        // included — for the region probe, so a latched client silences
        // every later round's probe. The probe is documented as per-round,
        // so clear the latch first. A non-ECS host pays one bounded curl
        // attempt per round (the latch still collapses the product-type
        // key series within a round); an ECS host recovers from a transient
        // failure on the next round instead of uploading to the wrong
        // region's project for the daemon's lifetime.
        self.client.clear_unreachable();
        // Probe the region once per round: detected → internal host; not
        // detected → cn-hangzhou + public host (see `RegionProbe`).
        let (region, use_internal) = self.resolve_region();
        let product_type = self.product_type();
        let telemetry_id = self.telemetry_id()?;
        let common =
            self.common_dimensions(&region, identity.as_ref(), &product_type, &telemetry_id);

        let mut offsets = self.load_offsets();
        let mut last_err: Option<UploaderError> = None;

        for component in self.discover_components() {
            // Finish the current round after SIGTERM. If the signal arrives
            // while sleeping, `run_loop` starts one final round before exit.
            let stored = offsets.get(&component).cloned();
            let collected = match self.collect_component(&component, stored.as_ref()) {
                Ok(Some(v)) => v,
                Ok(None) => continue,
                Err(e) => {
                    last_err = Some(UploaderError::Io(e));
                    continue;
                }
            };
            let (lines, new_offset) = collected;
            // A record is one complete JSON object. Anything else in the file
            // (a torn write, two records fused by a missing newline, an
            // outside writer) is not a record, so `stream_body` drops it
            // instead of shipping it as opaque text. The offset must still
            // advance past it: that is what keeps a malformed line from
            // starving the rest of the component's tail.
            let (body, dropped) = stream_body(
                &lines,
                link_id.as_deref(),
                &common,
                &self.config.topic,
                &self.config.source,
                unix_now(),
                false,
            )?;
            if dropped > 0 {
                eprintln!(
                    "[anolisa] telemetry: dropped {dropped} non-JSON line(s) from `{component}`"
                );
            }
            if dropped == lines.len() {
                // Nothing shippable, but the dropped lines are consumed.
                offsets.insert(component, new_offset);
                self.save_offsets(&offsets)?;
                continue;
            }
            // logstore is the component name (e.g. agent-sec-core.jsonl →
            // logstore agent-sec-core).
            let url = endpoint.track_url(&region, use_internal, &component);
            // The raw lines are already folded into `body`; release them
            // before the POST so the round's peak footprint is body-only.
            drop(lines);
            match post(&url, &body) {
                Ok(()) => {}
                Err(UploaderError::Http { code: 404, .. }) => {
                    // Logstore does not exist (or WebTracking not enabled);
                    // advance the offset so we don't retry this component
                    // forever, and continue with the remaining components.
                    eprintln!("[anolisa] telemetry: logstore `{component}` not found, skipping");
                }
                Err(UploaderError::Http { code, .. })
                    if (400..500).contains(&code) && code != 408 && code != 429 =>
                {
                    // Client error: the request itself is invalid (e.g., malformed
                    // body or unsupported content). Retrying the same payload will
                    // never succeed, so advance the offset to avoid blocking the
                    // pipeline indefinitely. The error is still logged above for
                    // visibility. 408 Request Timeout and 429 Too Many Requests
                    // are excluded: per RFC 9110 they are retryable (the server
                    // invites a repeat, possibly later), so they fall through to
                    // the retryable arm below and the batch is resent next round.
                    eprintln!(
                        "[anolisa] telemetry: logstore `{component}` rejected request with HTTP {code}, skipping"
                    );
                }
                Err(e) => {
                    // Do not advance offset; retry next round.
                    last_err = Some(e);
                    continue;
                }
            }
            offsets.insert(component, new_offset);
            self.save_offsets(&offsets)?;
        }

        match last_err {
            Some(e) => Err(e),
            None => Ok(()),
        }
    }
}

// ── Body assembly (free fn for unit testing) ─────────────────────────

/// Assemble the PutWebtracking request body.
///
/// Each source line is parsed as a JSON object (falling back to
/// `{"raw": <line>}`), then enriched with `__time__` (Unix seconds), the
/// common dimensions, and — when linked — the `link_id`. Common dimensions
/// never overwrite fields the component already set. The originating
/// component is conveyed by the destination logstore (and any `component`
/// field the source line already carries), so it is not injected here.
///
/// The production uploader pre-filters lines to complete JSON objects (the
/// private `stream_body` helper), so the `raw` fallback only serves direct
/// callers of this helper.
///
/// PutWebtracking requires every field value inside `__logs__` to be a
/// string; non-string values produce `PostBodyInvalid: Value in log is not
/// string data type`. Values are therefore normalized to strings here.
pub fn build_body(
    lines: &[String],
    link_id: Option<&str>,
    common: &BTreeMap<String, Value>,
    topic: &str,
    source: &str,
) -> Result<String, serde_json::Error> {
    stream_body(lines, link_id, common, topic, source, unix_now(), true).map(|(body, _)| body)
}

/// Stream-assemble the request body, one log entry at a time.
///
/// Entries are parsed, enriched, serialized into the output buffer, and
/// dropped before the next line is touched. Materializing the whole round as
/// a `Vec<Value>` instead would multiply the resident footprint of a
/// 1000-line batch — every `Value` field is its own heap allocation, and
/// glibc keeps those small-object arenas resident after they are freed —
/// which is exactly the cost the slim `anolisa-telemetry` worker exists to
/// avoid. Peak memory is therefore the raw lines plus the final body plus
/// one entry's transient tree.
///
/// With `raw_fallback = false`, a line that does not parse as a JSON object
/// is not a record (a torn write, two records fused by a missing newline, an
/// outside writer): it is dropped and counted in the returned `dropped`
/// tally instead of being shipped as opaque text. The caller must still
/// advance the offset past the dropped lines; that is what prevents them
/// from being re-read forever. With `raw_fallback = true`, non-object lines
/// are wrapped as `{"raw": <line>}` (direct callers of [`build_body`] only).
///
/// The output is byte-identical to serializing a materialized
/// `serde_json::json!` tree: entries serialize in BTreeMap key order and the
/// envelope keys are emitted in the same sorted order
/// (`__logs__`, `__source__`, `__topic__`), as locked by
/// `test_build_body_matches_materialized_reference`.
fn stream_body(
    lines: &[String],
    link_id: Option<&str>,
    common: &BTreeMap<String, Value>,
    topic: &str,
    source: &str,
    now: u64,
    raw_fallback: bool,
) -> Result<(String, usize), serde_json::Error> {
    let mut out: Vec<u8> = Vec::new();
    out.extend_from_slice(b"{\"__logs__\":[");
    let mut entries = 0usize;
    let mut dropped = 0usize;
    for line in lines {
        let obj = match parse_log_object(line, now, link_id, common) {
            Some(obj) => obj,
            None if raw_fallback => {
                let mut m = Map::new();
                m.insert("raw".to_string(), Value::String(line.clone()));
                enrich_log_object(m, now, link_id, common)
            }
            None => {
                dropped += 1;
                continue;
            }
        };
        if entries > 0 {
            out.push(b',');
        }
        entries += 1;
        serde_json::to_writer(&mut out, &obj)?;
    }
    out.extend_from_slice(b"],\"__source__\":");
    serde_json::to_writer(&mut out, source)?;
    out.extend_from_slice(b",\"__topic__\":");
    serde_json::to_writer(&mut out, topic)?;
    out.push(b'}');
    // serde_json only emits valid UTF-8, so this cannot fail in practice; it
    // is kept total (no `unwrap`) per crate error-handling conventions.
    let body = String::from_utf8(out).map_err(|e| {
        serde_json::Error::io(io::Error::new(io::ErrorKind::InvalidData, e.utf8_error()))
    })?;
    Ok((body, dropped))
}

/// Parse one source line into the enriched, stringified log map, or `None`
/// when the line is not a JSON object.
fn parse_log_object(
    line: &str,
    now: u64,
    link_id: Option<&str>,
    common: &BTreeMap<String, Value>,
) -> Option<Map<String, Value>> {
    let obj: Map<String, Value> = match serde_json::from_str::<Value>(line) {
        Ok(Value::Object(m)) => m,
        _ => return None,
    };
    Some(enrich_log_object(obj, now, link_id, common))
}

/// Enrich one log entry with the fields every record carries.
///
/// Parsed objects and the `raw`-wrapped fallback get the same treatment:
/// `__time__` (Unix seconds), the common dimensions (which never overwrite
/// fields the source already set), the linked `link_id`, and the
/// PutWebtracking string normalization.
fn enrich_log_object(
    mut obj: Map<String, Value>,
    now: u64,
    link_id: Option<&str>,
    common: &BTreeMap<String, Value>,
) -> Map<String, Value> {
    obj.insert("__time__".to_string(), Value::from(now));
    for (k, v) in common {
        obj.entry(k.clone()).or_insert_with(|| v.clone());
    }
    if let Some(id) = link_id {
        obj.insert("link_id".to_string(), Value::String(id.to_string()));
    }
    stringify_log_values(obj)
}

/// Normalize a log object's field values to strings.
///
/// SLS PutWebtracking only accepts string values inside `__logs__`; numbers,
/// booleans, and nested structures must be serialized as strings. `null`
/// values are dropped because they have no string representation that SLS
/// accepts.
fn stringify_log_values(obj: Map<String, Value>) -> Map<String, Value> {
    obj.into_iter()
        .filter_map(|(k, v)| match v {
            Value::String(s) => Some((k, Value::String(s))),
            Value::Null => None,
            other => Some((k, Value::String(other.to_string()))),
        })
        .collect()
}

fn unix_now() -> u64 {
    std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map(|d| d.as_secs())
        .unwrap_or(0)
}

/// Read complete (newline-terminated) lines from `path` starting at byte
/// `offset`. Returns the trimmed non-empty lines plus the number of bytes
/// consumed (up to and including the last newline). A trailing partial line
/// is left for the next round.
///
/// Path-based convenience kept for the direct unit tests below: production
/// code opens each file exactly once and reads through that handle (see
/// `collect_component`), so the stat, the offset choice, and the read all
/// describe the same inode.
#[cfg(test)]
fn read_from(path: &Path, offset: u64, max_lines: usize) -> io::Result<(Vec<String>, u64)> {
    let f = File::open(path)?;
    read_from_handle(f, offset, max_lines)
}

/// Handle-based counterpart of [`read_from`]: the caller opens the file and
/// supplies the metadata used to pick `offset`, so both refer to the same
/// inode even if the path is swapped underneath (e.g. by logrotate).
///
/// Reads raw bytes and decodes each line lossily: a record whose bytes are not
/// valid UTF-8 (a write torn by ENOSPC, a crash splitting a multi-byte
/// character, or an outside writer) keeps its position in the stream and
/// ships with U+FFFD replacements. A hard decode error would instead pin the
/// offset just before the damaged line and re-fail on it every round, so one
/// corrupt record would block the whole component's tail forever.
fn read_from_handle(
    mut file: File,
    offset: u64,
    max_lines: usize,
) -> io::Result<(Vec<String>, u64)> {
    use std::io::{BufRead, BufReader};
    file.seek(SeekFrom::Start(offset))?;
    let mut reader = BufReader::new(file);

    let mut lines = Vec::new();
    let mut consumed: u64 = 0;
    let mut raw: Vec<u8> = Vec::new();
    loop {
        raw.clear();
        let n = reader.read_until(b'\n', &mut raw)?;
        if n == 0 {
            break; // EOF
        }
        // Only complete lines (terminated by '\n') are consumed; a trailing
        // partial line is left for the next round.
        if raw.last() != Some(&b'\n') {
            break;
        }
        // Count the bytes before decoding: a damaged record must still move
        // the offset past itself. This also covers a truncated tail whose
        // partial multi-byte sequence never became valid UTF-8.
        consumed += n as u64;
        let trimmed = trim_line_end(&raw);
        if !trimmed.is_empty() {
            lines.push(String::from_utf8_lossy(trimmed).into_owned());
        }
        if max_lines > 0 && lines.len() >= max_lines {
            break;
        }
    }
    Ok((lines, consumed))
}

/// Strip trailing `'\n'` / `'\r'` bytes from one raw line.
fn trim_line_end(mut line: &[u8]) -> &[u8] {
    while let Some((last, rest)) = line.split_last() {
        if *last != b'\n' && *last != b'\r' {
            break;
        }
        line = rest;
    }
    line
}

/// Whether `offset` in `file` points just past a newline byte.
///
/// The uploader only persists offsets at complete-line boundaries — an
/// offset advances only after a `'\n'`-terminated line was consumed — so a
/// stored offset that lands mid-line cannot have been recorded for this
/// file. Inode equality alone cannot prove file identity: a rotation
/// deletes the tailed file immediately before the fresh file is created,
/// and a sequentially-allocating filesystem (ext4) can hand the freed
/// inode to that fresh file, routing a stale offset through the
/// same-inode branch (reproduced on a v100 ext4 host, where only the
/// mid-line tail of the fresh file ever shipped). A mid-line landing is
/// the fingerprint of such a recycled inode; returning `false` tells the
/// caller to restart from the beginning of the file.
///
/// The check cannot fire on a legitimately-tailed file (every persisted
/// offset sits just past a `'\n'` of that same inode), so it never
/// discards a valid position; its only blind spot is a recycled file that
/// coincidentally holds a newline exactly at the stale byte, where the
/// stale offset is applied as before — the same outcome as without this
/// guard, and far cheaper than widening the offsets cache with content
/// fingerprints.
fn offset_starts_after_newline(file: &mut File, offset: u64) -> bool {
    use std::io::Read;
    if offset == 0 {
        return true;
    }
    let mut one = [0u8; 1];
    file.seek(SeekFrom::Start(offset - 1)).is_ok()
        && matches!(file.read(&mut one), Ok(1) if one[0] == b'\n')
}

#[cfg(unix)]
fn inode_of(meta: &fs::Metadata) -> u64 {
    use std::os::unix::fs::MetadataExt;
    meta.ino()
}

#[cfg(not(unix))]
fn inode_of(_meta: &fs::Metadata) -> u64 {
    0
}

#[cfg(test)]
/// An inode value guaranteed different from every live inode in `avoid`.
///
/// Test-only derivation for offsets that must describe a file that no
/// longer exists: filesystems allocate inodes sequentially, so a fixed or
/// single-inode-derived constant can collide with a file the test (or the
/// code under test) keeps alive, silently routing the test through the
/// wrong branch. Starting past the maximum of all real inodes and bumping
/// over any collision makes the mismatch deterministic regardless of how
/// the runner's filesystem allocates.
fn inode_distinct_from(avoid: &[u64]) -> u64 {
    let mut candidate = avoid.iter().copied().max().unwrap_or(0).wrapping_add(1);
    while avoid.contains(&candidate) {
        candidate = candidate.wrapping_add(1);
    }
    candidate
}

// ── Signal handling (unix) ───────────────────────────────────────────

/// Set by the SIGTERM handler so the upload loop can finish one round and exit.
#[cfg(unix)]
static TERM: std::sync::atomic::AtomicBool = std::sync::atomic::AtomicBool::new(false);

/// SIGTERM handler: flips [`TERM`] so the upload loop exits promptly.
#[cfg(unix)]
extern "C" fn handle_term(_: i32) {
    TERM.store(true, std::sync::atomic::Ordering::SeqCst);
}

// ── Loop + single-instance + spawn (unix) ────────────────────────────

#[cfg(unix)]
mod unix_runtime {
    use super::*;
    use std::os::unix::process::CommandExt;
    use std::process::{Command, Stdio};
    use std::sync::atomic::Ordering;
    use std::time::{Duration, Instant};

    use nix::fcntl::{Flock, FlockArg};

    // Bring the signal flag + handler (defined in the parent module) into
    // scope so the rest of this module can use them unqualified.
    use super::{TERM, handle_term};

    /// Time to hold the lock after spawning the child so the child enters its
    /// own wait loop before we release it. This closes the race where another
    /// `ensure_running` call observes the lock as free between our drop and the
    /// child's acquisition.
    const LOCK_HANDOVER_MILLIS: Duration = Duration::from_millis(100);
    /// Maximum time a freshly spawned loop waits for the parent to release the
    /// lock before giving up.
    const LOCK_WAIT_TIMEOUT: Duration = Duration::from_secs(1);
    /// Polling interval while waiting for the single-instance lock.
    const LOCK_WAIT_INTERVAL: Duration = Duration::from_millis(20);

    impl Uploader {
        /// Run the upload loop until the opt-out marker appears or SIGTERM is
        /// received. Waits briefly for the single-instance lock so a parent
        /// `ensure_running` can hand it over; if another instance owns it,
        /// returns `Ok` immediately (self-heal, no duplicate loop).
        pub fn run_loop(&self) -> Result<(), UploaderError> {
            let _lock = match self.wait_for_lock(LOCK_WAIT_TIMEOUT)? {
                Some(lock) => lock,
                None => return Ok(()), // already running elsewhere
            };

            // Defensive: ensure the ops dir exists so components can write even
            // if a prior authoritative `enable` did not pre-create it. This is
            // non-authoritative; the opt-out marker and 0666 jsonl files remain
            // `enable`/`ensure_ops_channel`'s responsibility.
            let _ = fs::create_dir_all(&self.config.ops_dir);

            // SIGTERM → flush once then exit gracefully.
            unsafe {
                let _ = nix::sys::signal::signal(
                    nix::sys::signal::Signal::SIGTERM,
                    nix::sys::signal::SigHandler::Handler(handle_term),
                );
            }

            loop {
                // Flush on start and every round; a failed round is logged,
                // not fatal.
                if let Err(e) = self.run_once() {
                    eprintln!("[anolisa] telemetry upload round failed: {e}");
                }
                // The round's transient allocations (line parsing, body
                // assembly) are dead here; hand them back so the daemon's
                // resident footprint tracks its live set instead of its
                // historical peak.
                trim_allocator_arenas();

                if self.config.disable_marker_path.exists() {
                    break; // disable took effect
                }
                if TERM.load(Ordering::SeqCst) {
                    // TERM arrived during the upload round. The round has now
                    // completed, so all records visible to it were flushed.
                    break;
                }

                if !self.sleep_interruptible() {
                    // TERM arrived while sleeping. Run one final round so data
                    // written since the previous poll is not left buffered.
                    if let Err(e) = self.run_once() {
                        eprintln!("[anolisa] telemetry final flush failed: {e}");
                    }
                    break;
                }
            }
            Ok(())
        }

        /// Ensure a loop is running: probe the lock non-blocking. If idle we
        /// spawn a detached loop and hold the lock for a short handover window
        /// so the child enters its own wait loop before we release it; if held,
        /// one is already running.
        pub fn ensure_running(&self) -> Result<(), UploaderError> {
            match self.try_lock()? {
                Some(_lock) => {
                    self.spawn_detached()?;
                    // Hold the lock briefly so the spawned child has time to
                    // start waiting before we release it. This prevents another
                    // concurrent `ensure_running` from observing a free lock.
                    std::thread::sleep(LOCK_HANDOVER_MILLIS);
                    Ok(())
                }
                None => Ok(()), // already running
            }
        }

        /// Acquire the single-instance lock non-blocking. `Ok(Some)` when
        /// acquired, `Ok(None)` when already held.
        fn try_lock(&self) -> Result<Option<Flock<File>>, UploaderError> {
            if let Some(parent) = self.config.lock_path.parent() {
                fs::create_dir_all(parent)?;
            }
            // flock does not depend on file contents; do not truncate so a
            // concurrent opener (e.g. `ensure_running` probing the lock) cannot
            // clobber the file while another instance holds it.
            let file = OpenOptions::new()
                .write(true)
                .create(true)
                .truncate(false)
                .open(&self.config.lock_path)?;
            match Flock::lock(file, FlockArg::LockExclusiveNonblock) {
                Ok(lock) => Ok(Some(lock)),
                Err((_, nix::errno::Errno::EWOULDBLOCK)) => Ok(None),
                Err((_, e)) => Err(UploaderError::Lock(e.to_string())),
            }
        }

        /// Acquire the single-instance lock, polling until `timeout` elapses.
        /// `Ok(Some)` when acquired, `Ok(None)` if the lock was held for the
        /// entire timeout period.
        fn wait_for_lock(&self, timeout: Duration) -> Result<Option<Flock<File>>, UploaderError> {
            let deadline = Instant::now() + timeout;
            loop {
                match self.try_lock()? {
                    Some(lock) => return Ok(Some(lock)),
                    None if Instant::now() < deadline => {
                        std::thread::sleep(LOCK_WAIT_INTERVAL);
                    }
                    None => return Ok(None),
                }
            }
        }

        fn spawn_detached(&self) -> Result<(), UploaderError> {
            let current_exe = std::env::current_exe()?;
            // Prefer the slim worker when the install ships it. The worker is
            // a dedicated binary taking bare service verbs; the CLI fallback
            // routes the same verbs through its hidden `telemetry`
            // subcommand, so the argument shapes differ.
            let (exe, args): (PathBuf, Vec<&str>) = match resident_worker_beside(&current_exe) {
                Some(worker) => (worker, vec!["upload", "--loop"]),
                None => (current_exe, vec!["telemetry", "upload", "--loop"]),
            };
            let mut cmd = Command::new(exe);
            cmd.args(args)
                .stdin(Stdio::null())
                .stdout(Stdio::null())
                .stderr(Stdio::null());
            unsafe {
                cmd.pre_exec(|| {
                    nix::unistd::setsid()
                        .map(|_| ())
                        .map_err(|e| io::Error::from_raw_os_error(e as i32))
                });
            }
            cmd.spawn()?;
            Ok(())
        }

        /// Sleep for `sleep_secs`, waking early on SIGTERM. Returns `false`
        /// when a term was observed mid-sleep.
        fn sleep_interruptible(&self) -> bool {
            let mut remaining = self.config.sleep_secs;
            while remaining > 0 {
                if TERM.load(Ordering::SeqCst) {
                    return false;
                }
                std::thread::sleep(Duration::from_secs(1));
                remaining -= 1;
            }
            !TERM.load(Ordering::SeqCst)
        }
    }
}

#[cfg(not(unix))]
impl Uploader {
    pub fn run_loop(&self) -> Result<(), UploaderError> {
        Err(UploaderError::Unsupported(
            "telemetry uploader loop requires a unix platform".to_string(),
        ))
    }

    pub fn ensure_running(&self) -> Result<(), UploaderError> {
        Err(UploaderError::Unsupported(
            "telemetry uploader spawn requires a unix platform".to_string(),
        ))
    }
}

/// Return allocator arenas freed during an upload round back to the OS.
///
/// One 1000-line round makes thousands of small `serde_json` allocations;
/// glibc keeps those small-object bins resident after they are freed, so the
/// loop's RSS would ratchet up with every round instead of settling back
/// near its idle footprint. `malloc_trim` consolidates free heap chunks and
/// releases them to the OS. musl has no such fragmentation ratchet (and no
/// `malloc_trim` symbol), and other platforms skip this entirely.
#[cfg(all(target_os = "linux", target_env = "gnu"))]
fn trim_allocator_arenas() {
    unsafe extern "C" {
        fn malloc_trim(pad: usize) -> i32;
    }
    // SAFETY: glibc's malloc_trim is thread-safe; the return value only
    // reports whether memory was handed back, which callers do not act on.
    unsafe {
        malloc_trim(0);
    }
}

#[cfg(not(all(target_os = "linux", target_env = "gnu")))]
fn trim_allocator_arenas() {}

// ── Unit tests ─────────────────────────────────────────────────────────

#[cfg(test)]
mod tests {
    use super::*;
    use tempfile::TempDir;

    fn test_endpoint(name: &str) -> Endpoint {
        Endpoint {
            project: format!("{name}-proj"),
        }
    }

    fn test_uploader(dir: &TempDir) -> Uploader {
        test_uploader_with_metadata(dir, "http://127.0.0.1:19999/no-such-endpoint")
    }

    fn test_uploader_with_metadata(dir: &TempDir, metadata_url: &str) -> Uploader {
        let ops = dir.path().join("ops");
        fs::create_dir_all(&ops).unwrap();
        Uploader::new(UploaderConfig {
            ops_dir: ops,
            offsets_path: dir.path().join("offsets.json"),
            lock_path: dir.path().join("uploader.lock"),
            register_path: dir.path().join("register.json"),
            release_path: dir.path().join("anolisa-release"),
            disable_marker_path: dir.path().join(".telemetry_disabled"),
            identity_cache_path: dir.path().join("identity.json"),
            metadata_url: metadata_url.to_string(),
            endpoint: test_endpoint("anon"),
            sleep_secs: 1,
            topic: "topic".to_string(),
            source: "source".to_string(),
            telemetry_id_path: dir.path().join("telemetry-id"),
        })
    }

    fn write_lines(path: &Path, content: &str) {
        fs::write(path, content).unwrap();
    }

    #[test]
    fn test_resident_worker_beside_requires_executable_sibling() {
        let dir = TempDir::new().unwrap();
        let cli = dir.path().join("anolisa");
        fs::write(&cli, "#!/bin/sh\n").unwrap();
        assert_eq!(resident_worker_beside(&cli), None);

        let worker = dir.path().join(TELEMETRY_WORKER_BIN);
        fs::write(&worker, "#!/bin/sh\n").unwrap();
        #[cfg(unix)]
        {
            use std::os::unix::fs::PermissionsExt as _;
            assert_eq!(
                resident_worker_beside(&cli),
                None,
                "a non-executable sibling must not be selected"
            );
            fs::set_permissions(&worker, fs::Permissions::from_mode(0o755)).unwrap();
        }
        assert_eq!(resident_worker_beside(&cli), Some(worker));
    }

    #[test]
    fn test_track_url_public_and_internal() {
        let ep = Endpoint {
            project: "proj".into(),
        };
        // Prefix + region → full project name in the host.
        assert_eq!(
            ep.track_url("cn-hangzhou", false, "agent-sec-core"),
            "https://proj-cn-hangzhou.cn-hangzhou.log.aliyuncs.com/logstores/agent-sec-core/track"
        );
        // Detected → internal host.
        assert_eq!(
            ep.track_url("cn-beijing", true, "cosh"),
            "https://proj-cn-beijing.cn-beijing-internal.log.aliyuncs.com/logstores/cosh/track"
        );
    }

    #[test]
    fn test_read_from_leaves_partial() {
        let dir = TempDir::new().unwrap();
        let path = dir.path().join("t.jsonl");
        fs::write(&path, "a\nb\npartial").unwrap();
        let (lines, consumed) = read_from(&path, 0, 0).unwrap();
        assert_eq!(lines, vec!["a".to_string(), "b".to_string()]);
        assert_eq!(consumed, 4); // "a\nb\n"
    }

    #[test]
    fn test_read_from_skips_blank() {
        let dir = TempDir::new().unwrap();
        let path = dir.path().join("t.jsonl");
        fs::write(&path, "a\n\nb\n").unwrap();
        let (lines, consumed) = read_from(&path, 0, 0).unwrap();
        assert_eq!(lines, vec!["a".to_string(), "b".to_string()]);
        assert_eq!(consumed, 5);
    }

    #[test]
    fn test_read_from_respects_max_lines() {
        let dir = TempDir::new().unwrap();
        let path = dir.path().join("t.jsonl");
        fs::write(&path, "a\nb\nc\nd\n").unwrap();
        let (lines, consumed) = read_from(&path, 0, 2).unwrap();
        assert_eq!(lines, vec!["a".to_string(), "b".to_string()]);
        assert_eq!(consumed, 4); // "a\nb\n"
    }

    #[test]
    fn test_build_body_shape_and_time() {
        let common = {
            let mut m = BTreeMap::new();
            m.insert("version".to_string(), Value::String("1.2.3".into()));
            m
        };
        let lines = vec![r#"{"k":"v"}"#.to_string(), "not-json".to_string()];
        let body = build_body(&lines, Some("lk"), &common, "topic", "src").unwrap();
        let parsed: Value = serde_json::from_str(&body).unwrap();

        assert_eq!(parsed["__topic__"], "topic");
        assert_eq!(parsed["__source__"], "src");
        let logs = parsed["__logs__"].as_array().unwrap();
        assert_eq!(logs.len(), 2);

        // First line: object preserved + enriched. No injected `component`.
        assert_eq!(logs[0]["k"], "v");
        assert!(logs[0].get("component").is_none());
        assert_eq!(logs[0]["version"], "1.2.3");
        assert_eq!(logs[0]["link_id"], "lk");
        // PutWebtracking only accepts string values, so `__time__` is stringified.
        assert!(logs[0]["__time__"].is_string());

        // Second line: non-JSON wrapped as raw, enriched like a parsed
        // object so the fallback entry carries the same dimensions.
        assert_eq!(logs[1]["raw"], "not-json");
        assert!(logs[1]["__time__"].is_string());
        assert_eq!(logs[1]["version"], "1.2.3");
        assert_eq!(logs[1]["link_id"], "lk");
    }

    #[test]
    fn test_build_body_stringifies_non_string_values() {
        let common = BTreeMap::new();
        let lines = vec![r#"{"n":42,"b":true,"null":null,"s":"keep"}"#.to_string()];
        let body = build_body(&lines, None, &common, "t", "s").unwrap();
        let parsed: Value = serde_json::from_str(&body).unwrap();
        let log = &parsed["__logs__"][0];

        assert_eq!(log["n"], "42");
        assert_eq!(log["b"], "true");
        assert!(log.get("null").is_none());
        assert_eq!(log["s"], "keep");
    }

    #[test]
    fn test_build_body_common_does_not_override() {
        let mut common = BTreeMap::new();
        common.insert("region".to_string(), Value::String("cn-common".into()));
        let lines = vec![r#"{"region":"cn-line"}"#.to_string()];
        let body = build_body(&lines, None, &common, "t", "s").unwrap();
        let parsed: Value = serde_json::from_str(&body).unwrap();
        // Component-provided field wins.
        assert_eq!(parsed["__logs__"][0]["region"], "cn-line");
        // No link_id when unlinked.
        assert!(parsed["__logs__"][0].get("link_id").is_none());
    }

    #[test]
    fn test_build_body_matches_materialized_reference() {
        // Byte-for-byte lock: the streaming assembly must produce exactly
        // what serializing a materialized `Vec<Value>` tree produced — same
        // BTreeMap key order for entries and the envelope, same value
        // stringification, same escaping. A drift here would silently change
        // the wire format consumers parse.
        let mut common = BTreeMap::new();
        common.insert("version".to_string(), Value::String("1.2.3".into()));
        let lines = vec![
            r#"{"k":"v","n":1}"#.to_string(),
            // Source-provided `link_id` is overwritten by the linked id.
            r#"{"region":"cn","link_id":"mine"}"#.to_string(),
            // A non-object line exercises the enriched `raw` fallback.
            "not-json".to_string(),
        ];
        let (body, dropped) = stream_body(
            &lines,
            Some("lk"),
            &common,
            "top\"ic",
            "sr c",
            1_700_000_000,
            true,
        )
        .unwrap();
        assert_eq!(dropped, 0);

        let reference = serde_json::to_string(&serde_json::json!({
            "__logs__": [
                // Both maps serialize in sorted key order, and values are
                // stringified like the uploader does for PutWebtracking.
                {"__time__": "1700000000", "k": "v", "n": "1", "version": "1.2.3", "link_id": "lk"},
                {"__time__": "1700000000", "region": "cn", "link_id": "lk", "version": "1.2.3"},
                {"__time__": "1700000000", "link_id": "lk", "raw": "not-json", "version": "1.2.3"},
            ],
            "__topic__": "top\"ic",
            "__source__": "sr c",
        }))
        .unwrap();
        assert_eq!(body, reference);
    }

    #[test]
    fn test_stream_body_counts_dropped_non_object_lines() {
        let lines = vec![r#"{"a":1}"#.to_string(), "not-json".to_string()];
        let (body, dropped) =
            stream_body(&lines, None, &BTreeMap::new(), "t", "s", 7, false).unwrap();
        assert_eq!(dropped, 1);
        let parsed: Value = serde_json::from_str(&body).unwrap();
        // Only the JSON-object line ships; the other is dropped, not wrapped
        // as `raw`.
        let logs = parsed["__logs__"].as_array().unwrap();
        assert_eq!(logs.len(), 1);
        assert_eq!(logs[0]["a"].as_str().unwrap(), "1");
        assert!(logs[0].get("raw").is_none());
    }

    #[test]
    fn test_common_dimensions_injects_identity_only_when_linked() {
        let dir = TempDir::new().unwrap();
        let up = test_uploader(&dir);
        let telemetry_id = up.telemetry_id().unwrap();

        // Unlinked (identity = None): no personal fields, but telemetry_id is always present.
        let anon = up.common_dimensions("cn-hangzhou", None, "unknown", &telemetry_id);
        assert!(!anon.contains_key("instance_id"));
        assert!(!anon.contains_key("uid"));
        assert!(anon.contains_key("telemetry_id"));
        assert!(!anon["telemetry_id"].as_str().unwrap().is_empty());

        // Linked: instance_id + uid ride on the common dimensions.
        let identity = Identity {
            instance_id: Some("i-abc".into()),
            uid: Some("1644215368948677".into()),
        };
        let named = up.common_dimensions("cn-hangzhou", Some(&identity), "unknown", &telemetry_id);
        assert_eq!(named["instance_id"], Value::String("i-abc".into()));
        assert_eq!(named["uid"], Value::String("1644215368948677".into()));
    }

    #[test]
    fn test_telemetry_id_persists() {
        let dir = TempDir::new().unwrap();
        let up = test_uploader(&dir);
        let id1 = up.telemetry_id().unwrap();
        let id2 = up.telemetry_id().unwrap();
        assert_eq!(id1, id2);
        let content = fs::read_to_string(&up.config.telemetry_id_path).unwrap();
        assert_eq!(content.trim(), id1);
    }

    #[test]
    fn test_run_once_skips_when_disabled_marker_present() {
        let dir = TempDir::new().unwrap();
        let up = test_uploader(&dir);
        write_lines(&up.jsonl_path("cosh"), "{\"a\":1}\n");
        // Opt-out marker present → no-op, no offsets file written.
        fs::write(&up.config.disable_marker_path, "").unwrap();
        up.run_once().unwrap();
        assert!(!up.config.offsets_path.exists());
    }

    #[test]
    fn test_run_once_reprobes_region_after_a_failed_round() {
        crate::telemetry::metadata::with_cloud_init_disabled(|| {
            // Pin the container probe to a bare-metal answer: on a container
            // test host the real probe would short-circuit the product-type
            // chain before the scripted server's expected desktop-id and
            // instance/instance-type keys, and the strict server would fail
            // on the connections that then never arrive.
            crate::telemetry::common::with_container_flavor(None, || {
                crate::telemetry::metadata::with_metadata_script(
                    // Round 1: exactly ONE connection is dropped — the region
                    // probe, which runs on a clone of the uploader's client.
                    // The transfer failure latches the shared flag, so the
                    // product-type desktop-id / instance-type probes (on the
                    // uploader's own client) short-circuit without connecting;
                    // the strict scripted server below fails if any second
                    // connection arrives before the next round clears the
                    // latch. Round 2 re-probes all keys: the scripted
                    // responses are consumed in order.
                    &["region-id"],
                    &[
                        ("region-id", 200, "cn-beijing\n"),
                        ("desktop-id", 404, "missing\n"),
                        ("instance/instance-type", 404, "missing\n"),
                    ],
                    |base| {
                        let dir = TempDir::new().unwrap();
                        let up = test_uploader_with_metadata(&dir, &format!("{base}/region-id"));
                        write_lines(&up.jsonl_path("cosh"), "{\"a\":1}\n");

                        let mut urls: Vec<String> = Vec::new();
                        up.run_once_with_post(|url, _| {
                            urls.push(url.to_string());
                            Ok(())
                        })
                        .unwrap();

                        write_lines(&up.jsonl_path("cosh"), "{\"a\":1}\n{\"b\":2}\n");
                        up.run_once_with_post(|url, body| {
                            urls.push(url.to_string());
                            assert!(
                                body.contains("\"region\":\"cn-beijing\""),
                                "round 2 must carry the detected region: {body}"
                            );
                            Ok(())
                        })
                        .unwrap();

                        assert_eq!(urls.len(), 2);
                        // Round 1 hit metadata transfer failures: the fallback
                        // public host in cn-hangzhou is correct for that round.
                        assert!(
                            urls[0].starts_with(
                                "https://anon-proj-cn-hangzhou.cn-hangzhou.log.aliyuncs.com"
                            ),
                            "round 1 (transfer failure) uses the fallback public host: {}",
                            urls[0]
                        );
                        // Round 2 re-probes and recovers: without the per-round
                        // latch reset, the latched client kept every later round
                        // on the cn-hangzhou public host for the daemon's life.
                        assert!(
                            urls[1].starts_with(
                                "https://anon-proj-cn-beijing.cn-beijing-internal.log.aliyuncs.com"
                            ),
                            "round 2 must use the detected internal host: {}",
                            urls[1]
                        );
                    },
                );
            });
        });
    }

    #[test]
    fn test_run_once_checkpoints_before_next_upload() {
        crate::telemetry::metadata::with_cloud_init_disabled(|| {
            for code in [200, 404, 400] {
                let dir = TempDir::new().unwrap();
                let up = test_uploader(&dir);
                write_lines(&up.jsonl_path("cosh"), "{\"a\":1}\n");
                write_lines(&up.jsonl_path("skillfs"), "{\"b\":2}\n");
                let (_, cosh_offset) = up.collect_component("cosh", None).unwrap().unwrap();
                let expected = Offsets::from([("cosh".to_string(), cosh_offset)]);

                let mut calls = 0;
                let result = up.run_once_with_post(|url, _| {
                    calls += 1;
                    if calls == 1 {
                        assert!(url.ends_with("/logstores/cosh/track"));
                        assert!(!up.config.offsets_path.exists());
                        if code == 200 {
                            Ok(())
                        } else {
                            Err(UploaderError::Http {
                                code,
                                url: url.to_string(),
                            })
                        }
                    } else {
                        assert!(url.ends_with("/logstores/skillfs/track"));
                        assert_eq!(up.load_offsets(), expected, "HTTP {code}");
                        Err(UploaderError::Network {
                            reason: "simulated stalled request".to_string(),
                        })
                    }
                });
                assert!(matches!(result, Err(UploaderError::Network { .. })));
                assert_eq!(calls, 2);
                assert_eq!(up.load_offsets(), expected);

                let restarted = test_uploader(&dir);
                let mut retries = 0;
                restarted
                    .run_once_with_post(|url, _| {
                        retries += 1;
                        assert!(url.ends_with("/logstores/skillfs/track"));
                        Ok(())
                    })
                    .unwrap();
                assert_eq!(retries, 1);
                let mut completed = expected;
                let (_, skillfs_offset) = up.collect_component("skillfs", None).unwrap().unwrap();
                completed.insert("skillfs".to_string(), skillfs_offset);
                assert_eq!(restarted.load_offsets(), completed);
            }
        });
    }

    #[test]
    fn test_run_once_preserves_retryable_offsets_and_continues() {
        crate::telemetry::metadata::with_cloud_init_disabled(|| {
            for code in [None, Some(503)] {
                let dir = TempDir::new().unwrap();
                let up = test_uploader(&dir);
                let path = up.jsonl_path("cosh");
                write_lines(&path, "{\"a\":1}\n");
                let (_, stored) = up.collect_component("cosh", None).unwrap().unwrap();
                up.save_offsets(&Offsets::from([("cosh".to_string(), stored.clone())]))
                    .unwrap();
                write_lines(&path, "{\"a\":1}\n{\"b\":2}\n");
                write_lines(&up.jsonl_path("skillfs"), "{\"c\":3}\n");

                let mut calls = 0;
                let result = up.run_once_with_post(|url, body| {
                    calls += 1;
                    if url.ends_with("/logstores/cosh/track") {
                        let body: Value = serde_json::from_str(body).unwrap();
                        assert_eq!(body["__logs__"].as_array().unwrap().len(), 1);
                        assert_eq!(body["__logs__"][0]["b"], "2");
                        match code {
                            Some(code) => Err(UploaderError::Http {
                                code,
                                url: url.to_string(),
                            }),
                            None => Err(UploaderError::Network {
                                reason: "simulated timeout".to_string(),
                            }),
                        }
                    } else {
                        assert!(url.ends_with("/logstores/skillfs/track"));
                        Ok(())
                    }
                });
                match code {
                    Some(_) => {
                        assert!(matches!(result, Err(UploaderError::Http { code: 503, .. })))
                    }
                    None => assert!(matches!(result, Err(UploaderError::Network { .. }))),
                }
                assert_eq!(calls, 2);
                let (_, skillfs_offset) = up.collect_component("skillfs", None).unwrap().unwrap();
                assert_eq!(
                    up.load_offsets(),
                    Offsets::from([
                        ("cosh".to_string(), stored),
                        ("skillfs".to_string(), skillfs_offset),
                    ])
                );
            }
        });
    }

    #[test]
    fn test_run_once_retries_http_408_429_instead_of_dropping() {
        crate::telemetry::metadata::with_cloud_init_disabled(|| {
            // 408 Request Timeout and 429 Too Many Requests are retryable per
            // RFC 9110: the offset must stay put so the buffered batch is resent
            // next round instead of being silently dropped.
            for code in [408, 429] {
                let dir = TempDir::new().unwrap();
                let up = test_uploader(&dir);
                write_lines(&up.jsonl_path("cosh"), "{\"a\":1}\n");

                let result = up.run_once_with_post(|_, _| {
                    Err(UploaderError::Http {
                        code,
                        url: "https://example.invalid/track".to_string(),
                    })
                });
                assert!(matches!(result,
                    Err(UploaderError::Http { code: c, .. }) if c == code));
                // Retryable: no offset was recorded, so nothing was consumed.
                assert!(up.load_offsets().is_empty());
            }

            // Positive control: a genuinely permanent 400 still advances.
            let dir = TempDir::new().unwrap();
            let up = test_uploader(&dir);
            write_lines(&up.jsonl_path("cosh"), "{\"a\":1}\n");
            up.run_once_with_post(|_, _| {
                Err(UploaderError::Http {
                    code: 400,
                    url: "https://example.invalid/track".to_string(),
                })
            })
            .unwrap();
            assert_eq!(up.load_offsets().len(), 1);
        });
    }

    #[test]
    fn test_run_once_stops_on_checkpoint_failure() {
        crate::telemetry::metadata::with_cloud_init_disabled(|| {
            let dir = TempDir::new().unwrap();
            let mut up = test_uploader(&dir);
            write_lines(&up.jsonl_path("cosh"), "{\"a\":1}\n");
            write_lines(&up.jsonl_path("skillfs"), "{\"b\":2}\n");
            let blocked = dir.path().join("not-a-directory");
            fs::write(&blocked, "").unwrap();
            up.config.offsets_path = blocked.join("offsets.json");

            let mut calls = 0;
            let result = up.run_once_with_post(|url, _| {
                calls += 1;
                assert!(url.ends_with("/logstores/cosh/track"));
                Ok(())
            });
            assert!(matches!(result, Err(UploaderError::Io(_))));
            assert_eq!(calls, 1);
            assert!(!up.config.offsets_path.exists());
        });
    }

    #[test]
    fn test_collect_component_fresh_and_incremental() {
        let dir = TempDir::new().unwrap();
        let up = test_uploader(&dir);
        let path = up.jsonl_path("cosh");
        write_lines(&path, "{\"a\":1}\n{\"b\":2}\n");

        let (lines, off) = up.collect_component("cosh", None).unwrap().unwrap();
        assert_eq!(lines.len(), 2);
        assert_eq!(off.offset, 16); // two 8-byte lines incl newline

        // No new data from the persisted offset.
        assert!(up.collect_component("cosh", Some(&off)).unwrap().is_none());

        // Append one line → only the new line is collected.
        let mut f = OpenOptions::new().append(true).open(&path).unwrap();
        f.write_all(b"{\"c\":3}\n").unwrap();
        let (lines2, off2) = up.collect_component("cosh", Some(&off)).unwrap().unwrap();
        assert_eq!(lines2, vec!["{\"c\":3}".to_string()]);
        assert_eq!(off2.offset, 24);
    }

    #[test]
    fn test_collect_component_invalid_utf8_line_does_not_stall_offsets() {
        let dir = TempDir::new().unwrap();
        let up = test_uploader(&dir);
        let path = up.jsonl_path("cosh");
        // A record damaged mid multi-byte character (torn write) between two
        // valid records. Decoding it as a hard error would pin the offset just
        // before it and re-fail every round, so neither the damaged line nor
        // the valid line after it would ever ship.
        let mut content = b"{\"a\":1}\n".to_vec();
        content.extend_from_slice(b"{\"msg\":\"\xe4\xb8\"}\n");
        content.extend_from_slice(b"{\"c\":3}\n");
        fs::write(&path, &content).unwrap();

        let (lines, off) = up.collect_component("cosh", None).unwrap().unwrap();
        assert_eq!(lines.len(), 3);
        assert_eq!(lines[0], "{\"a\":1}");
        assert!(lines[1].contains('\u{FFFD}'), "damaged line: {}", lines[1]);
        assert_eq!(lines[2], "{\"c\":3}");
        // The damaged record's bytes were consumed, so the offset sits past it.
        assert_eq!(off.offset, content.len() as u64);
        // Nothing left behind: the next round starts clean.
        assert!(up.collect_component("cosh", Some(&off)).unwrap().is_none());
    }

    #[test]
    fn test_collect_component_invalid_utf8_residue_still_drains() {
        let dir = TempDir::new().unwrap();
        let up = test_uploader(&dir);
        let path = up.jsonl_path("cosh");
        let rotated = up.rotated_path("cosh");
        // The rotated residue carries a damaged record: it must not abort the
        // drain, otherwise the fresh file's head would be skipped as well.
        fs::write(&rotated, b"{\"ok\":1}\n{\"bad\":\"\xff\"}\n").unwrap();
        write_lines(&path, "{\"fresh\":1}\n");
        let stored = FileOffset {
            inode: inode_of(&fs::metadata(&rotated).unwrap()),
            offset: 0,
        };

        let (lines, off) = up
            .collect_component("cosh", Some(&stored))
            .unwrap()
            .unwrap();
        assert_eq!(lines.len(), 3);
        assert_eq!(lines[0], "{\"ok\":1}");
        assert!(lines[1].contains('\u{FFFD}'), "damaged line: {}", lines[1]);
        assert_eq!(lines[2], "{\"fresh\":1}");
        assert_eq!(off.inode, inode_of(&fs::metadata(&path).unwrap()));
        assert_eq!(off.offset, "{\"fresh\":1}\n".len() as u64);
    }

    #[test]
    fn test_run_once_drops_non_json_lines_and_advances() {
        crate::telemetry::metadata::with_cloud_init_disabled(|| {
            let dir = TempDir::new().unwrap();
            let up = test_uploader(&dir);
            let path = up.jsonl_path("cosh");
            // The middle line is damaged (lossy decoding yields `{"a":}`,
            // which is not JSON). Only complete JSON objects are records, so
            // it is dropped — never shipped as opaque text — while both valid
            // records still ship and the offset moves past the dropped line.
            let content = b"{\"a\":1}\n{\"a\":\xff}\n{\"b\":2}\n";
            fs::write(&path, content).unwrap();

            let mut bodies = Vec::new();
            up.run_once_with_post(|_, body| {
                bodies.push(body.to_string());
                Ok(())
            })
            .unwrap();

            assert_eq!(bodies.len(), 1);
            let parsed: Value = serde_json::from_str(&bodies[0]).unwrap();
            let logs = parsed["__logs__"].as_array().unwrap();
            assert_eq!(logs.len(), 2);
            assert_eq!(logs[0]["a"].as_str().unwrap(), "1");
            assert_eq!(logs[1]["b"].as_str().unwrap(), "2");
            assert_eq!(up.load_offsets()["cosh"].offset, content.len() as u64);
        });
    }

    #[test]
    fn test_run_once_all_malformed_lines_advance_without_post() {
        crate::telemetry::metadata::with_cloud_init_disabled(|| {
            let dir = TempDir::new().unwrap();
            let up = test_uploader(&dir);
            let path = up.jsonl_path("cosh");
            // Nothing shippable: an empty POST must not be attempted, yet the
            // offset has to move past the dropped lines, otherwise they would
            // be re-read on every round.
            let content = b"garbage\n{\"a\":\xff}\n";
            fs::write(&path, content).unwrap();

            let mut posts = 0;
            up.run_once_with_post(|_, _| {
                posts += 1;
                Ok(())
            })
            .unwrap();

            assert_eq!(posts, 0);
            assert_eq!(up.load_offsets()["cosh"].offset, content.len() as u64);
            // The consumed lines are not retried on the next round.
            assert!(
                up.collect_component("cosh", Some(&up.load_offsets()["cosh"]))
                    .unwrap()
                    .is_none()
            );
        });
    }

    #[test]
    fn test_collect_component_rotation_drains_residue() {
        let dir = TempDir::new().unwrap();
        let up = test_uploader(&dir);
        let path = up.jsonl_path("cosh");
        write_lines(&path, "{\"a\":1}\n{\"b\":2}\n");

        // Consume the first line only.
        let stored = FileOffset {
            inode: inode_of(&fs::metadata(&path).unwrap()),
            offset: 8,
        };

        // Simulate logrotate rename mode: move active file to .1, create a
        // fresh active file with a NEW inode + one new line.
        fs::rename(&path, up.rotated_path("cosh")).unwrap();
        write_lines(&path, "{\"c\":3}\n");

        let (lines, off) = up
            .collect_component("cosh", Some(&stored))
            .unwrap()
            .unwrap();
        // Residue of rotated file (second line) + new file line.
        assert_eq!(
            lines,
            vec!["{\"b\":2}".to_string(), "{\"c\":3}".to_string()]
        );
        // New offset tracks the fresh file's inode + consumed bytes.
        assert_eq!(off.inode, inode_of(&fs::metadata(&path).unwrap()));
        assert_eq!(off.offset, 8);
    }

    #[test]
    fn test_collect_component_residue_inode_mismatch_drains_from_start() {
        let dir = TempDir::new().unwrap();
        let up = test_uploader(&dir);
        let path = up.jsonl_path("cosh");

        // The stored offset refers to a rotated file that has since been
        // rotated away again (double rotation): the `.jsonl.1` present now
        // has a different inode, so the stale byte offset must not be
        // applied to it.
        write_lines(&up.rotated_path("cosh"), "{\"a\":1}\n{\"b\":2}\n");
        write_lines(&path, "{\"c\":3}\n");
        // A third file kept alive for the whole test: it stands in for any
        // extra temp file the surrounding code may create alongside the
        // pair (e.g. offsets.json or its atomic-rename temp), and its real
        // inode is excluded below.
        let third = dir.path().join("third-witness.tmp");
        write_lines(&third, "");
        // The fabricated inode must differ from BOTH real inodes: it must
        // not match the rotated file (else the stale offset is applied) nor
        // the fresh active file (filesystems allocate sequentially, so
        // rotated + 1 can be exactly the fresh inode and take the
        // current-file branch instead). Deriving it from all live inodes
        // keeps the mismatch branch taken regardless of allocation.
        let stored = FileOffset {
            inode: inode_distinct_from(&[
                inode_of(&fs::metadata(up.rotated_path("cosh")).unwrap()),
                inode_of(&fs::metadata(&path).unwrap()),
                inode_of(&fs::metadata(&third).unwrap()),
            ]),
            offset: 5,
        };

        let (lines, off) = up
            .collect_component("cosh", Some(&stored))
            .unwrap()
            .unwrap();
        // Applying the stale offset would slice the rotated file mid-line
        // (first line "1}"); the mismatch must drain from the start instead.
        assert_eq!(
            lines,
            vec![
                "{\"a\":1}".to_string(),
                "{\"b\":2}".to_string(),
                "{\"c\":3}".to_string()
            ]
        );
        assert_eq!(off.inode, inode_of(&fs::metadata(&path).unwrap()));
        assert_eq!(off.offset, 8);
    }

    #[test]
    fn test_rotated_drain_binds_stat_and_read_to_one_handle() {
        let dir = TempDir::new().unwrap();
        let up = test_uploader(&dir);
        let rotated = up.rotated_path("cosh");
        write_lines(&rotated, "{\"old\":1}\n");

        // The exact production sequence from collect_component: open once,
        // stat the handle, then read through the same handle. Swapping the
        // path underneath (the logrotate window between a path stat and a
        // path re-open) must not change what the metadata described or what
        // the read returns.
        let handle = File::open(&rotated).unwrap();
        let stat_inode = inode_of(&handle.metadata().unwrap());

        fs::rename(&rotated, dir.path().join("swapped-out")).unwrap();
        write_lines(&rotated, "{\"new\":1}\n");

        let (lines, consumed) = read_from_handle(handle, 0, 0).unwrap();
        // The read still serves the file the stat described...
        assert_eq!(lines, vec!["{\"old\":1}".to_string()]);
        assert_eq!(consumed, "{\"old\":1}\n".len() as u64);
        // ...and the new tenant of the path is a different file, so a
        // persisted {stat_inode, offset} can never be mistaken for it.
        assert_ne!(stat_inode, inode_of(&fs::metadata(&rotated).unwrap()));
    }

    #[test]
    fn test_collect_component_residue_cap_survives_rotated_swap() {
        let dir = TempDir::new().unwrap();
        let up = test_uploader(&dir);
        let path = up.jsonl_path("cosh");
        let rotated = up.rotated_path("cosh");

        // More residue than one round drains: the continuation offset must
        // describe the file that was actually drained, never the path's next
        // tenant.
        let mut residue = String::new();
        for i in 0..MAX_LINES_PER_ROUND {
            residue.push_str(&format!("{{\"old\":{i}}}\n"));
        }
        residue.push_str("{\"tail\":1}\n");
        write_lines(&rotated, &residue);
        write_lines(&path, "{\"fresh\":1}\n");
        let stored = FileOffset {
            inode: inode_of(&fs::metadata(&rotated).unwrap()),
            offset: 0,
        };

        let (lines, cont) = up
            .collect_component("cosh", Some(&stored))
            .unwrap()
            .unwrap();
        assert_eq!(lines.len(), MAX_LINES_PER_ROUND);
        assert_eq!(lines[0], "{\"old\":0}".to_string());
        assert_eq!(cont.inode, stored.inode);
        assert_eq!(
            cont.offset,
            residue.len() as u64 - "{\"tail\":1}\n".len() as u64
        );

        // logrotate swaps the rotated path before the next round: the
        // continuation offset must not be applied to the new file.
        fs::rename(&rotated, dir.path().join("gone.1")).unwrap();
        write_lines(&rotated, "{\"new\":1}\n{\"new\":2}\n");
        let mut f = OpenOptions::new().append(true).open(&path).unwrap();
        f.write_all(b"{\"fresh\":2}\n").unwrap();

        let (lines2, off2) = up.collect_component("cosh", Some(&cont)).unwrap().unwrap();
        // New rotated file drains from the start; the fresh file restarts
        // from 0 because round 1 hit the cap before draining it.
        assert_eq!(
            lines2,
            vec![
                "{\"new\":1}".to_string(),
                "{\"new\":2}".to_string(),
                "{\"fresh\":1}".to_string(),
                "{\"fresh\":2}".to_string(),
            ]
        );
        assert_eq!(off2.inode, inode_of(&fs::metadata(&path).unwrap()));
        assert_eq!(off2.offset, 24);
    }

    #[test]
    fn retry_pinned_offset_slices_wrong_rotated_file() {
        crate::telemetry::metadata::with_cloud_init_disabled(|| {
            // A double rotation while a retryable failure pins the offset
            // leaves the pinned offset describing a deleted file. On a
            // sequentially-allocating filesystem (ext4, per the v100
            // reproduction) the deleted file's inode is recycled for the new
            // `.jsonl.1`, so the drain's inode check alone cannot tell the
            // files apart and the pinned byte offset slices the new rotated
            // file mid-line: its first line never ships intact. Inode reuse is
            // not deterministically reproducible on every filesystem, so the
            // post-recycling offsets.json is modeled directly (the pinned byte
            // offset is kept, its inode re-pointed at the file that received
            // the recycled inode).
            let dir = TempDir::new().unwrap();
            let up = test_uploader(&dir);
            let path = up.jsonl_path("cosh");
            let rotated = up.rotated_path("cosh");

            // Round 1 ships file A's only line; the offset pins at its length.
            write_lines(&path, "{\"a\":1}\n");
            up.run_once_with_post(|_, _| Ok(())).unwrap();
            let pinned = up.load_offsets()["cosh"].clone();
            assert_eq!(pinned.offset, 8);

            // A retryable server failure (503 — 408/429 are not yet carved out
            // as retryable on this branch's base) keeps the offset pinned
            // while more data lands in A and the two rotations happen
            // underneath it.
            let mut a = OpenOptions::new().append(true).open(&path).unwrap();
            a.write_all(b"{\"a\":2}\n").unwrap();
            up.run_once_with_post(|_, _| {
                Err(UploaderError::Http {
                    code: 503,
                    url: "https://example.invalid/track".to_string(),
                })
            })
            .unwrap_err();
            assert_eq!(up.load_offsets()["cosh"], pinned);

            // Double rotation: A → .jsonl.1 → deleted, B → .jsonl.1, C active.
            fs::rename(&path, &rotated).unwrap();
            write_lines(&path, "{\"v\":\"b1\"}\n{\"v\":\"b2\"}\n");
            let graveyard = dir.path().join("cosh.jsonl.2");
            fs::rename(&rotated, &graveyard).unwrap();
            fs::rename(&path, &rotated).unwrap();
            fs::remove_file(&graveyard).unwrap();
            write_lines(&path, "{\"v\":\"c1\"}\n");

            // A's inode was recycled for the new .jsonl.1 (B): the pinned
            // offset now claims B's inode at A's byte position.
            let mut offsets = up.load_offsets();
            offsets.insert(
                "cosh".to_string(),
                FileOffset {
                    inode: inode_of(&fs::metadata(&rotated).unwrap()),
                    offset: pinned.offset,
                },
            );
            up.save_offsets(&offsets).unwrap();

            // The next round must ship B whole — b1 included — plus C, with no
            // mid-line fragment. Applying the pinned offset would ship
            // [{raw:"\"}"},{v:"b2"},{v:"c1"}] and never ship b1.
            let mut bodies = Vec::new();
            up.run_once_with_post(|_, body| {
                bodies.push(body.to_string());
                Ok(())
            })
            .unwrap();
            assert_eq!(bodies.len(), 1);
            let parsed: Value = serde_json::from_str(&bodies[0]).unwrap();
            let logs = parsed["__logs__"].as_array().unwrap();
            let shipped: Vec<String> = logs
                .iter()
                .map(|log| match log.get("v").and_then(Value::as_str) {
                    Some(v) => v.to_string(),
                    None => format!("raw:{}", log["raw"].as_str().unwrap_or("?")),
                })
                .collect();
            assert_eq!(shipped, vec!["b1", "b2", "c1"]);
        });
    }

    #[test]
    fn retry_pinned_offset_slices_recycled_active_file() {
        crate::telemetry::metadata::with_cloud_init_disabled(|| {
            // The same-file flavor observed on v100: the deleted A's inode was
            // recycled for the NEW ACTIVE file, so the pinned offset routes
            // through the same-inode branch and only the mid-line tail of the
            // fresh file would ship (the head before the pinned byte is never
            // read). The recycled state is modeled directly, as above.
            let dir = TempDir::new().unwrap();
            let up = test_uploader(&dir);
            let path = up.jsonl_path("cosh");
            let rotated = up.rotated_path("cosh");

            // Round 1 ships A and pins the offset at 8.
            write_lines(&path, "{\"a\":1}\n");
            up.run_once_with_post(|_, _| Ok(())).unwrap();
            let pinned = up.load_offsets()["cosh"].clone();
            assert_eq!(pinned.offset, 8);

            // Double rotation underneath the pinned offset: A → deleted, the
            // quiet middle generation B → .jsonl.1, fresh active C long enough
            // to reach past the pinned byte.
            fs::rename(&path, &rotated).unwrap();
            write_lines(&path, "");
            let graveyard = dir.path().join("cosh.jsonl.2");
            fs::rename(&rotated, &graveyard).unwrap();
            fs::rename(&path, &rotated).unwrap();
            fs::remove_file(&graveyard).unwrap();
            write_lines(&path, "{\"v\":\"c1\"}\n{\"v\":\"c2\"}\n");

            // A's inode was recycled for the new active file C.
            let stored = FileOffset {
                inode: inode_of(&fs::metadata(&path).unwrap()),
                offset: pinned.offset,
            };

            // The pinned offset must not be applied to C: C must ship whole
            // from its beginning. Applying it would slice C at byte 8 and
            // upload only [{raw:"\"}"},{v:"c2"}].
            let (lines, off) = up
                .collect_component("cosh", Some(&stored))
                .unwrap()
                .unwrap();
            assert_eq!(
                lines,
                vec!["{\"v\":\"c1\"}".to_string(), "{\"v\":\"c2\"}".to_string()]
            );
            assert_eq!(off.inode, inode_of(&fs::metadata(&path).unwrap()));
            assert_eq!(off.offset, 22);
        });
    }

    #[test]
    fn test_collect_component_truncation_resets() {
        let dir = TempDir::new().unwrap();
        let up = test_uploader(&dir);
        let path = up.jsonl_path("cosh");
        write_lines(&path, "{\"a\":1}\n{\"b\":2}\n");
        let inode = inode_of(&fs::metadata(&path).unwrap());

        // Offset points past a now-shrunk file → treat as truncation.
        let stored = FileOffset { inode, offset: 999 };
        write_lines(&path, "{\"x\":9}\n");
        let (lines, off) = up
            .collect_component("cosh", Some(&stored))
            .unwrap()
            .unwrap();
        assert_eq!(lines, vec!["{\"x\":9}".to_string()]);
        assert_eq!(off.offset, 8);
    }

    #[test]
    fn test_discover_components_excludes_rotated() {
        let dir = TempDir::new().unwrap();
        let up = test_uploader(&dir);
        write_lines(&up.jsonl_path("cosh"), "");
        write_lines(&up.jsonl_path("skillfs"), "");
        write_lines(&up.rotated_path("cosh"), "");
        let components = up.discover_components();
        assert_eq!(components, vec!["cosh".to_string(), "skillfs".to_string()]);
    }

    #[test]
    fn test_offsets_round_trip() {
        let dir = TempDir::new().unwrap();
        let up = test_uploader(&dir);
        let mut offsets = Offsets::new();
        offsets.insert(
            "cosh".to_string(),
            FileOffset {
                inode: 42,
                offset: 100,
            },
        );
        up.save_offsets(&offsets).unwrap();
        let loaded = up.load_offsets();
        assert_eq!(loaded, offsets);
    }
}
