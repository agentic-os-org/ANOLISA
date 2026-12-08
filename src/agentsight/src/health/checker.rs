//! Background health check loop
//!
//! Periodically scans for agent processes, detects their listening ports,
//! and probes them via HTTP to determine health status.

use std::collections::{HashMap, HashSet};
use std::fs;
use std::path::Path;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Mutex, RwLock};
use std::thread;
use std::time::{Duration, Instant};

use super::port_detector::detect_listening_ports;
use super::store::{AgentHealthState, AgentHealthStatus, AgentRole, HealthStore, now_ms};
use crate::config::CmdlineRule;
use crate::discovery::AgentScanner;
use crate::interruption::{
    InterruptionEvent, InterruptionType, ProcessExitStatus, is_reap_worker_agent,
    was_pid_oom_killed,
};
use crate::storage::sqlite::{GenAISqliteStore, InterruptionStore};

/// Infer the UI role for a discovered agent.
///
/// Rules (in order):
///   1. ports != empty            → Gateway (real service with TCP port)
///   2. agent has no service port → Client (stand-alone CLI like Codex
///                                  whose UI card adds no value when
///                                  there is no gateway endpoint)
///   3. parent is same agent_name → Worker (genuine fork, fold under parent)
///   4. otherwise                 → Gateway (independent process, own card)
///
/// Two separately-launched hermes/openclaw client instances are
/// independent (no parent-child link, different terminals), so they
/// each deserve their own primary card; only true forks go into the
/// associated-processes drawer of their parent.
fn infer_agent_role(
    agent_name: &str,
    ports: &[u16],
    ppid: Option<u32>,
    agent_name_by_pid: &HashMap<u32, String>,
) -> AgentRole {
    if !ports.is_empty() {
        return AgentRole::Gateway;
    }
    if agent_name == "Codex" {
        return AgentRole::Client;
    }
    if let Some(pp) = ppid {
        if agent_name_by_pid
            .get(&pp)
            .map(|n| n == agent_name)
            .unwrap_or(false)
        {
            return AgentRole::Worker;
        }
    }
    AgentRole::Gateway
}

/// Read the process working directory from the configured procfs root.
///
/// Returns None when `<PID>/cwd` cannot be read, e.g. the pid is gone.
fn read_workspace_path(pid: u32) -> Option<String> {
    read_workspace_path_from(crate::utils::procfs::proc_root(), pid)
}

/// Read `<root>/<pid>/cwd` as a symlink target.
///
/// The root is a parameter so the lookup can be tested against a fixture
/// procfs, mirroring [`read_ppid_from`]. Reading `cwd` through the configured
/// root keeps `workspace_path` pointing at the agent's actual working
/// directory when the observer reads a bind-mounted host procfs.
///
/// The target is decoded lossily: a directory name may hold non-UTF-8 bytes
/// (the kernel does not require names to be UTF-8), and `to_str` returned
/// `None` for exactly those, so `workspace_path` — the documented default
/// protection scope — went missing for an agent working in such a directory.
/// Every other procfs symlink read in this crate decodes the same way
/// (`discovery::scanner` for `exe`, `genai::helpers` for `exe`,
/// `health::port_detector` for the fd links), and [`read_ppid_from`] in this
/// file already tolerates the same class of non-UTF-8 procfs content.
fn read_workspace_path_from(root: &Path, pid: u32) -> Option<String> {
    fs::read_link(root.join(pid.to_string()).join("cwd"))
        .ok()
        .map(|path| path.to_string_lossy().into_owned())
}

/// Outcome of one HTTP probe request.
///
/// Split out of `probe_agent` so the port loop can decide whether another
/// address family is worth trying without duplicating the ureq call.
#[derive(Debug)]
enum ProbeOutcome {
    /// An HTTP response arrived (any status code) — the latency observed.
    Answered(u64),
    /// The connection was refused or unreachable outright.
    Refused(String),
    /// The connection was established but the response timed out.
    TimedOut(String),
}

/// Background health checker that periodically probes discovered agents
pub struct HealthChecker {
    store: Arc<RwLock<HealthStore>>,
    interval: Duration,
    http_timeout: Duration,
    /// Optional interruption store for writing agent_crash events
    interruption_store: Option<Arc<InterruptionStore>>,
    /// Optional GenAI store for querying pending calls and marking them interrupted
    genai_store: Option<Arc<GenAISqliteStore>>,
    /// Offline entries whose crash decision had to be deferred because the
    /// pending-call query failed.
    ///
    /// `mark_stale_offline` reports only the entries that *just* went offline, so
    /// a deferred one would otherwise never be examined again: the crash it may
    /// represent would go unrecorded and the entry would sit in the store until
    /// the TTL cleanup removed it.
    deferred_offline: Mutex<Vec<AgentHealthStatus>>,
    /// Discovery rules used by each scan.
    ///
    /// Seeded with the built-in set so an embedder that never supplies a
    /// configuration keeps working, and replaced by
    /// [`Self::with_cmdline_rules`] with the rules the loaded configuration
    /// resolved to — the same source the trace path scans with.
    cmdline_rules: Vec<CmdlineRule>,
}

impl HealthChecker {
    /// Create a new HealthChecker.
    ///
    /// # Arguments
    /// * `store` - Shared health store for writing results
    /// * `interval` - Time between health check cycles
    pub fn new(store: Arc<RwLock<HealthStore>>, interval: Duration) -> Self {
        Self {
            store,
            interval,
            http_timeout: Duration::from_secs(5),
            interruption_store: None,
            genai_store: None,
            deferred_offline: Mutex::new(Vec::new()),
            cmdline_rules: crate::config::default_cmdline_rules(),
        }
    }

    /// Scan with the configured `cmdline` rules instead of the built-in ones.
    ///
    /// An empty list means the configuration carried no `cmdline` section, so
    /// the built-in rules stay in effect — the fallback `AgentSight::new`
    /// applies on the trace path.
    pub fn with_cmdline_rules(mut self, rules: Vec<CmdlineRule>) -> Self {
        if !rules.is_empty() {
            self.cmdline_rules = rules;
        }
        self
    }

    /// Create with an interruption store so offline events trigger `agent_crash`.
    pub fn with_interruption_store(mut self, interruption_store: Arc<InterruptionStore>) -> Self {
        self.interruption_store = Some(interruption_store);
        self
    }

    /// Create with a GenAI store to query pending calls on agent crash.
    pub fn with_genai_store(mut self, genai_store: Arc<GenAISqliteStore>) -> Self {
        self.genai_store = Some(genai_store);
        self
    }

    /// Spawns the health check loop on a background thread.
    pub fn start(self, running: Arc<AtomicBool>) -> thread::JoinHandle<()> {
        thread::spawn(move || self.run(&running))
    }

    /// Main health check loop (blocking).
    fn run(self, running: &AtomicBool) {
        log::info!(
            "Health checker started: interval={}s, http_timeout={}s",
            self.interval.as_secs(),
            self.http_timeout.as_secs(),
        );

        while running.load(Ordering::SeqCst) {
            self.check_once();
            let deadline = Instant::now() + self.interval;
            while running.load(Ordering::SeqCst) && Instant::now() < deadline {
                let remaining = deadline.saturating_duration_since(Instant::now());
                thread::sleep(remaining.min(Duration::from_millis(100)));
            }
        }
        log::info!("Health checker stopped");
    }

    /// Perform a single health check cycle for all discovered agents.
    fn check_once(&self) {
        let mut scanner = AgentScanner::from_rules(&self.cmdline_rules, &[]);
        let agents = scanner.scan();

        let active_pids: HashSet<u32> = agents.iter().map(|a| a.pid).collect();

        // Mark gone processes as Offline (instead of deleting immediately)
        let newly_offline = if let Ok(mut store) = self.store.write() {
            store.last_scan_time = now_ms();
            let offline = store.mark_stale_offline(&active_pids);
            // 自动清理超过 5 分钟的 Offline 条目，避免历史 PID 在 Sidebar 长期残留
            const OFFLINE_TTL_MS: u64 = 5 * 60 * 1000;
            let removed = store.cleanup_stale_offline(OFFLINE_TTL_MS);
            if removed > 0 {
                log::info!(
                    "HealthStore: cleaned {} stale offline entries (TTL={}s)",
                    removed,
                    OFFLINE_TTL_MS / 1000
                );
            }
            offline
        } else {
            vec![]
        };

        let mut newly_offline = newly_offline;
        if let Ok(mut deferred) = self.deferred_offline.lock() {
            newly_offline.append(&mut deferred);
        }
        self.record_offline_agent_crashes(&newly_offline);

        log::debug!("Health check: found {} agent(s)", agents.len());

        // Collect agent names by PID for role inference (detect parent-child within same agent)
        let agent_name_by_pid: HashMap<u32, String> = agents
            .iter()
            .map(|a| (a.pid, a.agent_info.name.clone()))
            .collect();

        // Pre-scan listening ports per pid (also avoids scanning /proc twice).
        let ports_by_pid: HashMap<u32, Vec<u16>> = agents
            .iter()
            .map(|a| (a.pid, detect_listening_ports(a.pid)))
            .collect();

        for agent in &agents {
            let workspace_path = read_workspace_path(agent.pid);
            let ports = ports_by_pid.get(&agent.pid).cloned().unwrap_or_default();
            // Cosh has no daemon process and does not support keepalive/restart.
            // Build restart_cmd only for agents that support it.
            let restart_cmd = if agent.agent_info.name == "Cosh" {
                None
            } else {
                Some(build_restart_cmd(&agent.exe_path, &agent.cmdline_args))
            };

            // Read parent PID from /proc/<pid>/stat for role inference
            let ppid = read_ppid(agent.pid);

            let role = infer_agent_role(&agent.agent_info.name, &ports, ppid, &agent_name_by_pid);

            let status = if ports.is_empty() {
                AgentHealthStatus {
                    pid: agent.pid,
                    agent_name: agent.agent_info.name.clone(),
                    category: agent.agent_info.category.clone(),
                    exe_path: agent.exe_path.clone(),
                    workspace_path,
                    ports: vec![],
                    status: AgentHealthState::NoPort,
                    last_check_time: now_ms(),
                    latency_ms: None,
                    error_message: None,
                    restart_cmd,
                    offline_since: None,
                    role,
                    parent_pid: ppid,
                    has_crash: false,
                }
            } else {
                self.probe_agent(agent, &ports, restart_cmd, role, ppid)
            };

            if let Ok(mut store) = self.store.write() {
                store.update(agent.pid, status);
            }
        }
    }

    /// Write agent_crash interruption events for processes that just went offline.
    ///
    /// Deduplication strategy:
    ///   - Cosh spawns 2 node processes per session (parent + worker). LLM traffic
    ///     may be recorded under either pid. We group all pids for the same agent_name
    ///     and query pending calls together for those without a confirmed clean exit.
    ///   - OpenClaw is a single-pid gateway that may serve multiple concurrent sessions.
    ///     All sessions for that pid are returned and each gets its own event.
    ///   - Deduplication key is (agent_name, session_id, conversation_id): at most one
    ///     agent_crash event is written per unique (agent, session, conversation) triple.
    ///
    /// Split out of `check_once` so the crash-vs-normal-shutdown decision can
    /// be unit-tested by injecting offline entries without scanning /proc.
    fn record_offline_agent_crashes(&self, newly_offline: &[AgentHealthStatus]) {
        if !newly_offline.is_empty() {
            if let Some(ref istore) = self.interruption_store {
                let now_ns = std::time::SystemTime::now()
                    .duration_since(std::time::UNIX_EPOCH)
                    .map(|d| d.as_nanos() as i64)
                    .unwrap_or(0);

                // Group newly-offline entries by agent_name so multi-process agents
                // (e.g. Cosh) are processed together in a single DB query.
                let mut by_agent: HashMap<String, Vec<&AgentHealthStatus>> = HashMap::new();
                for offline in newly_offline {
                    by_agent
                        .entry(offline.agent_name.clone())
                        .or_default()
                        .push(offline);
                }

                // Dedup key: (agent_name, session_id, conversation_id)
                let mut seen_conv: HashSet<(String, Option<String>, Option<String>)> =
                    HashSet::new();

                // Track PIDs that had crash events (for sidebar display filtering)
                let mut crash_pids = HashSet::<u32>::new();

                for (agent_name, group) in &by_agent {
                    let pids: Vec<i32> = group.iter().map(|o| o.pid as i32).collect();
                    // Trace mode records each agent's raw exit status into the
                    // shared interruption DB, and both branches below read it:
                    // a trace-confirmed clean exit retires the crash question,
                    // and an unknown exit keeps the historical fallback.
                    let exit_status_by_pid: HashMap<i32, ProcessExitStatus> = pids
                        .iter()
                        .filter_map(|&p| {
                            istore
                                .get_process_exit_recent(p, 120)
                                .map(|raw| (p, ProcessExitStatus::decode(raw)))
                        })
                        .collect();

                    let eligible: Vec<_> = group
                        .iter()
                        .copied()
                        .filter(|o| {
                            !recorded_clean_exit(&exit_status_by_pid, agent_name, o.pid as i32)
                        })
                        .collect();
                    let eligible_pids: Vec<_> = eligible.iter().map(|o| o.pid as i32).collect();

                    // ── Branch A: pending (in-flight) LLM calls ──────────────────────────
                    // "We could not ask" is not "there were none": with an empty
                    // list the agent is written off as a normal shutdown, which
                    // records no crash and lets `remove_normal_exits` erase the
                    // only trace of it. Defer the decision to the next cycle
                    // instead.
                    let Some(pending_calls) = self.get_pending_calls_with_pids(&eligible_pids)
                    else {
                        if let Ok(mut deferred) = self.deferred_offline.lock() {
                            deferred.extend(eligible.iter().map(|entry| (**entry).clone()));
                        }
                        continue;
                    };

                    if !pending_calls.is_empty() {
                        let mut by_conv: HashMap<
                            (Option<String>, Option<String>),
                            Vec<(i32, String)>,
                        > = HashMap::new();
                        for (pid, call_id, session_id, _, conversation_id) in pending_calls {
                            by_conv
                                .entry((session_id, conversation_id))
                                .or_default()
                                .push((pid, call_id));
                        }
                        // Snapshot trace-mode keys before the loop so our own
                        // inserts cannot suppress later conversations. Consult
                        // every pid because trace may record a sibling's exit,
                        // but dedup only the conversation it actually covered.
                        let trace_recorded_convs = match istore
                            .agent_crash_conversations_recent(&pids, 120)
                        {
                            Ok(convs) => convs,
                            Err(e) => {
                                log::warn!(
                                    "Failed to query trace-recorded agent_crash for pids={pids:?}: {e}"
                                );
                                HashSet::new()
                            }
                        };
                        // Several conversations can share one owner and one dmesg lookup.
                        let mut oom_by_pid = HashMap::new();
                        for ((session_id, conversation_id), calls) in &by_conv {
                            let dedup_key = (
                                agent_name.clone(),
                                session_id.clone(),
                                conversation_id.clone(),
                            );
                            if !seen_conv.insert(dedup_key) {
                                log::debug!(
                                    "Skipping duplicate agent_crash for {agent_name} session={session_id:?} conversation={conversation_id:?}"
                                );
                                continue;
                            }
                            if trace_recorded_convs
                                .contains(&(session_id.clone(), conversation_id.clone()))
                            {
                                log::debug!(
                                    "Skipping agent_crash for pids={pids:?} session={session_id:?} conversation={conversation_id:?} — already recorded by trace mode",
                                );
                                continue;
                            }
                            let owner_pid = calls.iter().map(|(pid, _)| *pid).max();
                            let Some(owner) = eligible
                                .iter()
                                .find(|o| Some(o.pid as i32) == owner_pid)
                                .or_else(|| eligible.iter().max_by_key(|o| o.pid))
                            else {
                                continue;
                            };
                            let is_oom = *oom_by_pid
                                .entry(owner.pid)
                                .or_insert_with(|| was_pid_oom_killed(owner.pid as i32));
                            let call_ids: Vec<&str> =
                                calls.iter().map(|(_, c)| c.as_str()).collect();
                            let mut detail = serde_json::json!({
                                "pid": owner.pid,
                                "agent_name": agent_name,
                                "exe_path": owner.exe_path.clone(),
                                "call_ids": call_ids,
                            });
                            if is_oom {
                                detail["oom"] = serde_json::json!(true);
                                detail["source"] = serde_json::json!("healthchecker+dmesg");
                            }
                            // Attach the trace-recorded exit status when
                            // available; omitted (not fabricated) when trace
                            // did not observe this pid's exit.
                            if let Some(status) = exit_status_by_pid.get(&(owner.pid as i32)) {
                                detail["exit_code"] = serde_json::json!(status.code);
                                detail["signal"] = serde_json::json!(status.signal);
                                detail["core_dump"] = serde_json::json!(status.core_dump);
                            }
                            let event = InterruptionEvent::new(
                                InterruptionType::AgentCrash,
                                session_id.clone(),
                                None,
                                conversation_id.clone(),
                                None,
                                Some(owner.pid as i32),
                                Some(agent_name.clone()),
                                now_ns,
                                Some(detail),
                            );
                            if let Err(e) = istore.insert(&event) {
                                log::warn!(
                                    "Failed to record agent_crash for pid={}: {}",
                                    owner.pid,
                                    e
                                );
                            } else {
                                log::info!(
                                    "Recorded agent_crash for {} (pid={}, session={:?}, conversation={:?}, {} call(s), oom={})",
                                    agent_name,
                                    owner.pid,
                                    session_id,
                                    conversation_id,
                                    calls.len(),
                                    is_oom
                                );
                            }
                        }
                        for o in &eligible {
                            self.mark_pending_interrupted(o.pid, "agent_crash");
                        }
                        crash_pids.extend(eligible.iter().map(|o| o.pid));
                    } else {
                        // An empty pending list is not proof of a normal exit:
                        // when trace mode records the crash it marks the dying
                        // pid's in-flight calls `interrupted` first, so a crash
                        // it already handled arrives here with nothing left to
                        // find. Only a group with no crash behind it is a
                        // graceful shutdown — the entry is what carries
                        // `has_crash` to the health page and the crash notifier,
                        // and `remove_normal_exits` drops it without that flag.
                        if eligible
                            .iter()
                            .any(|o| istore.agent_crash_exists_recent(o.pid as i32, 120))
                        {
                            crash_pids.extend(eligible.iter().map(|o| o.pid));
                        } else if let Some(owner) =
                            eligible.iter().find(|o| was_pid_oom_killed(o.pid as i32))
                        {
                            let oom_pid = owner.pid as i32;
                            // A dmesg-confirmed OOM kill is an `agent_crash`
                            // even without an in-flight call to correlate it
                            // with — the rule the startup recovery applies to a
                            // known agent comm, for the same reason: an idle
                            // CLI between calls is the common case, and
                            // dropping it as noise hides the crash. This is the
                            // only path that can report it live: trace's exit
                            // path records a crash only for a pid that still
                            // has pending calls, and `recover_oom_events` runs
                            // at a trace startup, so on a serve-only host
                            // nothing else would ever record the kill.
                            let mut detail = serde_json::json!({
                                "pid": oom_pid,
                                "agent_name": agent_name,
                                "exe_path": owner.exe_path.clone(),
                                "oom": true,
                                "source": "healthchecker+dmesg",
                            });
                            // Attach the trace-recorded exit status when
                            // available; omitted (not fabricated) when trace
                            // did not observe this pid's exit.
                            if let Some(status) = exit_status_by_pid.get(&oom_pid) {
                                detail["exit_code"] = serde_json::json!(status.code);
                                detail["signal"] = serde_json::json!(status.signal);
                                detail["core_dump"] = serde_json::json!(status.core_dump);
                            }
                            let event = InterruptionEvent::new(
                                InterruptionType::AgentCrash,
                                None,
                                None,
                                None,
                                None,
                                Some(oom_pid),
                                Some(agent_name.clone()),
                                now_ns,
                                Some(detail),
                            );
                            if let Err(e) = istore.insert(&event) {
                                log::warn!(
                                    "Failed to record an OOM agent_crash for pid={oom_pid}: {e}"
                                );
                            } else {
                                log::info!(
                                    "Recorded agent_crash for {agent_name} (pid={oom_pid}, oom=true) with no in-flight calls"
                                );
                            }
                            crash_pids.extend(eligible.iter().map(|o| o.pid));
                        } else {
                            log::debug!(
                                "Agent {agent_name} (pids={pids:?}) exited with no pending calls — treating as normal shutdown"
                            );
                        }
                    }
                }

                // Update store: mark crash PIDs, then remove normal exits — but
                // only when every group was actually decided. An undecided entry
                // is kept so the next cycle can still record its crash.
                let undecided = self
                    .deferred_offline
                    .lock()
                    .map(|deferred| !deferred.is_empty())
                    .unwrap_or(true);
                if let Ok(mut store) = self.store.write() {
                    for pid in &crash_pids {
                        store.mark_has_crash(*pid);
                    }
                    if undecided {
                        log::debug!(
                            "Keeping offline entries whose crash decision could not be made yet"
                        );
                    } else {
                        let removed = store.remove_normal_exits();
                        if removed > 0 {
                            log::debug!(
                                "Removed {removed} normal-exit entries from health store (no crash event)"
                            );
                        }
                    }
                }
            }
        }
    }

    /// Probe an agent's ports via HTTP and return its health status.
    ///
    /// Tries each port in order on IPv4 loopback, and on IPv6 loopback when
    /// the IPv4 attempt was refused.
    /// - 2xx/3xx/4xx/5xx response         → Healthy
    /// - Read timeout (process is hung)   → Hung
    /// - Connection refused / unreachable → Unhealthy
    fn probe_agent(
        &self,
        agent: &crate::discovery::DiscoveredAgent,
        ports: &[u16],
        restart_cmd: Option<Vec<String>>,
        role: AgentRole,
        parent_pid: Option<u32>,
    ) -> AgentHealthStatus {
        let mut last_error = String::new();
        let workspace_path = read_workspace_path(agent.pid);
        // 标记是否遇到了超时错误（区分 hung vs unreachable）
        let mut timed_out = false;

        for &port in ports {
            // detect_listening_ports reports the port from /proc/net/tcp6 as
            // well, and a listener bound to the IPv6 loopback only refuses
            // the IPv4 probe while serving happily. Retry the same port on
            // [::1] before writing it off; a refused connect returns
            // immediately, so a genuinely dead port pays one extra syscall.
            for url in [
                format!("http://127.0.0.1:{port}/"),
                format!("http://[::1]:{port}/"),
            ] {
                match self.probe_url(&url) {
                    ProbeOutcome::Answered(latency) => {
                        return AgentHealthStatus {
                            pid: agent.pid,
                            agent_name: agent.agent_info.name.clone(),
                            category: agent.agent_info.category.clone(),
                            exe_path: agent.exe_path.clone(),
                            workspace_path: workspace_path.clone(),
                            ports: ports.to_vec(),
                            status: AgentHealthState::Healthy,
                            last_check_time: now_ms(),
                            latency_ms: Some(latency),
                            error_message: None,
                            restart_cmd: restart_cmd.clone(),
                            offline_since: None,
                            role: role.clone(),
                            parent_pid,
                            has_crash: false,
                        };
                    }
                    ProbeOutcome::TimedOut(message) => {
                        // 任一地址超时都视为 hung；不再尝试其它地址。
                        timed_out = true;
                        last_error = message;
                        break;
                    }
                    ProbeOutcome::Refused(message) => {
                        last_error = message;
                    }
                }
            }
            log::debug!(
                "Health probe failed for {} (pid={}) on port {}",
                agent.agent_info.name,
                agent.pid,
                port
            );
        }

        // 所有端口均失败 — 根据错误类型决定状态
        let status = if timed_out {
            AgentHealthState::Hung
        } else {
            AgentHealthState::Unhealthy
        };

        AgentHealthStatus {
            pid: agent.pid,
            agent_name: agent.agent_info.name.clone(),
            category: agent.agent_info.category.clone(),
            exe_path: agent.exe_path.clone(),
            workspace_path,
            ports: ports.to_vec(),
            status,
            last_check_time: now_ms(),
            latency_ms: None,
            error_message: Some(last_error),
            restart_cmd,
            offline_since: None,
            role,
            parent_pid,
            has_crash: false,
        }
    }

    /// GET one probe URL once.
    ///
    /// Any HTTP response — 2xx through 5xx — means the process is alive and
    /// answering, so it maps to [`ProbeOutcome::Answered`] with the observed
    /// latency. A transport failure is split by whether it timed out (the
    /// process accepted the connection but never answered) or was refused
    /// outright; the caller decides whether another address family is worth
    /// trying.
    fn probe_url(&self, url: &str) -> ProbeOutcome {
        let start = Instant::now();
        // Do not follow 3xx redirects into arbitrary targets: a 3xx from the
        // agent already proves it is answering, and following redirects would
        // misclassify loops/HTTPS targets and let local processes trigger SSRF.
        let result = ureq::AgentBuilder::new()
            .timeout_connect(self.http_timeout)
            .timeout_read(self.http_timeout)
            .redirects(0)
            .build()
            .get(url)
            .call();
        let latency = start.elapsed().as_millis() as u64;
        match result {
            Ok(_) => ProbeOutcome::Answered(latency),
            // 非 2xx 响应 — 进程仍在响应
            Err(ureq::Error::Status(..)) => ProbeOutcome::Answered(latency),
            Err(ureq::Error::Transport(e)) => {
                let msg = e.to_string();
                // ureq 的读超时 / 写超时消息均包含 "timed out"
                if msg.to_lowercase().contains("timed out") {
                    ProbeOutcome::TimedOut(format!("响应超时 ({latency}ms): {msg}"))
                } else {
                    ProbeOutcome::Refused(msg)
                }
            }
        }
    }

    /// Query pending LLM calls for multiple PIDs at once.
    ///
    /// Returns a list of (pid, call_id, session_id, trace_id, conversation_id) tuples.
    fn get_pending_calls_with_pids(
        &self,
        pids: &[i32],
    ) -> Option<Vec<(i32, String, Option<String>, Option<String>, Option<String>)>> {
        if pids.is_empty() {
            return Some(vec![]);
        }
        if let Some(ref genai_store) = self.genai_store {
            match genai_store.list_pending_with_pids(pids) {
                Ok(calls) => Some(calls),
                Err(e) => {
                    log::error!(
                        "Failed to query pending calls for pids={pids:?}, deferring the crash \
                         decision: {e}"
                    );
                    None
                }
            }
        } else {
            // No GenAI store: there is nothing to ask, so the answer is a real
            // "no pending calls" rather than an unknown.
            Some(vec![])
        }
    }

    /// Mark all pending calls for a PID as interrupted in genai_events.
    fn mark_pending_interrupted(&self, pid: u32, itype: &str) {
        if let Some(ref genai_store) = self.genai_store {
            if let Err(e) = genai_store.mark_pending_interrupted_for_pid(pid as i32, itype) {
                log::warn!("Failed to mark pending calls as interrupted for pid={pid}: {e}");
            }
        }
    }
}

/// 构造重启命令向量：[exe, arg1, arg2, ...]
///
/// 过滤掉空字符串，保证命令有效。
fn build_restart_cmd(exe_path: &str, cmdline_args: &[String]) -> Vec<String> {
    let mut cmd = vec![exe_path.to_string()];
    // cmdline_args[0] 通常是 exe 本身（argv[0]），跳过以避免重复
    let args: Vec<_> = cmdline_args
        .iter()
        .skip(1)
        .filter(|a| !a.is_empty())
        .cloned()
        .collect();
    cmd.extend(args);
    cmd
}

/// Whether trace recorded an exit for `pid` that retires the crash question.
///
/// A voluntary exit with status 0 is a normal shutdown, and so is the SIGTERM
/// reap every per-request worker family performs between requests. Missing
/// records mean trace did not observe the exit at all, so the caller keeps its
/// fallback behavior instead of reading "unknown" as "clean".
fn recorded_clean_exit(
    exit_status_by_pid: &HashMap<i32, ProcessExitStatus>,
    agent_name: &str,
    pid: i32,
) -> bool {
    exit_status_by_pid.get(&pid).is_some_and(|status| {
        status.is_clean() || (status.is_graceful_reap() && is_reap_worker_agent(agent_name))
    })
}

/// Read the parent PID (ppid) from `<procfs root>/<pid>/stat`.
/// Returns None if the file cannot be read or parsed.
fn read_ppid(pid: u32) -> Option<u32> {
    read_ppid_from(&crate::utils::procfs::proc_pid_entry(pid, "stat"))
}

/// Read the parent PID from a `<procfs root>/<pid>/stat` file.
///
/// The file embeds the process name in parentheses, and the kernel allows
/// non-UTF-8 bytes in a name (`prctl(PR_SET_NAME)`, or an executable whose
/// name is not valid UTF-8).  `read_to_string` rejected such a file outright,
/// so the ppid — plain ASCII further along the same line — could not be read
/// and the agent lost its parent association.  Decode lossily: the ASCII
/// fields keep their positions, so the parse below is unaffected.
fn read_ppid_from(path: &std::path::Path) -> Option<u32> {
    let bytes = std::fs::read(path).ok()?;
    let stat = String::from_utf8_lossy(&bytes);
    // Format: "pid (comm) state ppid ..."
    // Find the closing ')' first (comm may contain spaces/parens)
    let after_comm = stat.rsplit_once(')')?.1;
    // after_comm = " state ppid ..."
    let mut fields = after_comm.split_whitespace();
    let _state = fields.next()?;
    let ppid_str = fields.next()?;
    ppid_str.parse::<u32>().ok()
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn health_checker_stops_and_joins() {
        let store = Arc::new(RwLock::new(HealthStore::new()));
        let checker = HealthChecker::new(store, Duration::from_secs(60));
        let running = Arc::new(AtomicBool::new(false));
        let started = Instant::now();

        checker.start(running).join().unwrap();

        assert!(started.elapsed() < Duration::from_secs(1));
    }

    /// Discovery rules come from the loaded configuration, the same source the
    /// trace path scans with. Scanning with the embedded defaults meant an
    /// agent a user added to `cmdline.allow` never got a health row (so it was
    /// missing from the dashboard and from the offline/`agent_crash`
    /// detection), while an agent the user's `cmdline.deny` excluded still did.
    #[test]
    fn check_once_uses_the_configured_cmdline_rules() {
        use std::os::unix::process::CommandExt;

        let Ok(mut fixture) = std::process::Command::new("sleep")
            .arg0("agentsight-health-fixture")
            .arg("30")
            .spawn()
        else {
            // No `sleep` on PATH: there is no process to observe.
            return;
        };
        let pid = fixture.id();

        let store = Arc::new(RwLock::new(HealthStore::new()));
        let checker = HealthChecker::new(Arc::clone(&store), Duration::from_secs(60))
            .with_cmdline_rules(vec![CmdlineRule {
                patterns: vec!["*agentsight-health-fixture*".to_string()],
                agent_name: Some("HealthFixture".to_string()),
                allow: true,
            }]);
        checker.check_once();

        let found = store
            .read()
            .unwrap()
            .all_agents()
            .into_iter()
            .find(|status| status.pid == pid);

        let _ = fixture.kill();
        let _ = fixture.wait();

        let status = found.expect("the configured rule must discover the fixture process");
        assert_eq!(status.agent_name, "HealthFixture");
    }

    #[test]
    fn with_cmdline_rules_keeps_the_builtin_set_for_an_empty_configuration() {
        // `AgentSight::new` treats "no cmdline section" as "use the built-in
        // rules"; the checker must resolve it the same way, or a serve on a
        // configuration without a `cmdline` block would report no agents.
        let store = Arc::new(RwLock::new(HealthStore::new()));
        let checker = HealthChecker::new(store, Duration::from_secs(60)).with_cmdline_rules(vec![]);
        assert_eq!(
            checker.cmdline_rules.len(),
            crate::config::default_cmdline_rules().len()
        );
    }

    #[test]
    fn test_read_ppid_current_process() {
        // Whatever the parent is, our own stat entry parses.
        assert!(read_ppid(std::process::id()).is_some());
    }

    /// A gateway bound to the IPv6 loopback only is still a listener
    /// `detect_listening_ports` reports (it reads /proc/net/tcp6 as well),
    /// but the probe used to try 127.0.0.1 alone — the IPv4 connect is
    /// refused by a healthy ::1-bound server, so the agent showed up as
    /// Unhealthy with "Connection refused" while serving fine.
    #[test]
    fn probe_reports_an_ipv6_loopback_listener_as_healthy() {
        use std::io::Write;

        let listener = match std::net::TcpListener::bind("[::1]:0") {
            Ok(listener) => listener,
            Err(error) => {
                // No IPv6 loopback in this environment (for example a
                // container with IPv6 disabled): nothing to probe.
                eprintln!("skipping: cannot bind [::1] ({error})");
                return;
            }
        };
        let port = listener.local_addr().expect("local addr").port();
        // Serve exactly the one request the probe makes. The thread is left
        // detached on purpose: the probe only reaches it after the fix, so a
        // pristine-main run leaves it blocked in accept() — joining would
        // hang the red run instead of failing it.
        std::thread::spawn(move || {
            if let Ok((mut stream, _)) = listener.accept() {
                let _ = stream.write_all(b"HTTP/1.1 200 OK\r\nContent-Length: 0\r\n\r\n");
            }
        });

        let agent = crate::discovery::DiscoveredAgent {
            pid: std::process::id(),
            agent_info: crate::discovery::AgentInfo::new(
                "FixtureGateway",
                vec![],
                "fixture gateway for probe tests",
                "gateway",
            ),
            exe_path: "/usr/bin/fixture".to_string(),
            cmdline_args: vec!["fixture".to_string()],
        };
        let checker = HealthChecker::new(
            Arc::new(RwLock::new(HealthStore::new())),
            Duration::from_secs(5),
        );
        let status = checker.probe_agent(&agent, &[port], None, AgentRole::Gateway, None);

        assert_eq!(
            status.status,
            AgentHealthState::Healthy,
            "a ::1-bound listener must answer the probe on [::1]: {}",
            status.error_message.unwrap_or_default()
        );
        assert!(status.latency_ms.is_some());
    }

    /// A port with nothing listening on either loopback must stay Unhealthy —
    /// the [::1] retry is a fallback, not a second chance for dead ports.
    #[test]
    fn probe_keeps_a_dead_port_unhealthy() {
        // Grab a port the kernel guarantees to be closed.
        let port = {
            let probe = std::net::TcpListener::bind("127.0.0.1:0").expect("bind probe");
            let port = probe.local_addr().expect("local addr").port();
            drop(probe);
            port
        };

        let agent = crate::discovery::DiscoveredAgent {
            pid: std::process::id(),
            agent_info: crate::discovery::AgentInfo::new(
                "FixtureGateway",
                vec![],
                "fixture gateway for probe tests",
                "gateway",
            ),
            exe_path: "/usr/bin/fixture".to_string(),
            cmdline_args: vec!["fixture".to_string()],
        };
        let checker = HealthChecker::new(
            Arc::new(RwLock::new(HealthStore::new())),
            Duration::from_secs(5),
        );
        let status = checker.probe_agent(&agent, &[port], None, AgentRole::Gateway, None);
        assert_eq!(status.status, AgentHealthState::Unhealthy);
        assert!(status.error_message.is_some());
    }

    fn fixture_gateway_agent() -> crate::discovery::DiscoveredAgent {
        crate::discovery::DiscoveredAgent {
            pid: std::process::id(),
            agent_info: crate::discovery::AgentInfo::new(
                "FixtureGateway",
                vec![],
                "fixture gateway for probe tests",
                "gateway",
            ),
            exe_path: "/usr/bin/fixture".to_string(),
            cmdline_args: vec!["fixture".to_string()],
        }
    }

    struct TestHttpServer {
        port: u16,
        hits: Arc<std::sync::atomic::AtomicUsize>,
        done: Arc<AtomicBool>,
        handle: Option<std::thread::JoinHandle<()>>,
    }

    impl TestHttpServer {
        fn spawn(response: Vec<u8>) -> Self {
            use std::io::{ErrorKind, Read, Write};
            use std::sync::atomic::{AtomicUsize, Ordering};

            let listener = std::net::TcpListener::bind("127.0.0.1:0").expect("bind test server");
            let port = listener.local_addr().expect("local addr").port();
            listener
                .set_nonblocking(true)
                .expect("configure nonblocking listener");

            let hits = Arc::new(AtomicUsize::new(0));
            let done = Arc::new(AtomicBool::new(false));
            let hits_bg = Arc::clone(&hits);
            let done_bg = Arc::clone(&done);

            let handle = std::thread::spawn(move || {
                while !done_bg.load(Ordering::Acquire) {
                    match listener.accept() {
                        Ok((mut stream, _)) => {
                            let _ = stream.set_nonblocking(false);
                            let _ = stream.set_read_timeout(Some(Duration::from_millis(200)));
                            let _ = stream.set_write_timeout(Some(Duration::from_millis(200)));
                            let mut buf = [0u8; 2048];
                            let mut total = 0;
                            while total < buf.len() {
                                match stream.read(&mut buf[total..]) {
                                    Ok(0) => break,
                                    Ok(n) => {
                                        total += n;
                                        if buf[..total].windows(4).any(|w| w == b"\r\n\r\n") {
                                            break;
                                        }
                                    }
                                    Err(_) => break,
                                }
                            }
                            hits_bg.fetch_add(1, Ordering::SeqCst);
                            let _ = stream.write_all(&response);
                            let _ = stream.flush();
                            let _ = stream.shutdown(std::net::Shutdown::Write);
                        }
                        Err(e) if e.kind() == ErrorKind::WouldBlock => {
                            std::thread::sleep(Duration::from_millis(5));
                        }
                        Err(_) => break,
                    }
                }
            });

            Self {
                port,
                hits,
                done,
                handle: Some(handle),
            }
        }

        fn hit_count(&self) -> usize {
            self.hits.load(std::sync::atomic::Ordering::SeqCst)
        }

        fn stop(&mut self) {
            self.done.store(true, std::sync::atomic::Ordering::Release);
            if let Some(handle) = self.handle.take() {
                let _ = handle.join();
            }
        }
    }

    impl Drop for TestHttpServer {
        fn drop(&mut self) {
            self.stop();
        }
    }

    #[test]
    fn probe_treats_redirect_loop_as_healthy_without_following() {
        let mut server = TestHttpServer::spawn(
            b"HTTP/1.1 302 Found\r\nLocation: /\r\nConnection: close\r\nContent-Length: 0\r\n\r\n"
                .to_vec(),
        );
        let checker = HealthChecker::new(
            Arc::new(RwLock::new(HealthStore::new())),
            Duration::from_secs(5),
        );
        let agent = fixture_gateway_agent();
        let status = checker.probe_agent(&agent, &[server.port], None, AgentRole::Gateway, None);
        server.stop();

        assert_eq!(
            status.status,
            AgentHealthState::Healthy,
            "a 3xx redirect proves the agent is answering cleanly: {}",
            status.error_message.unwrap_or_default()
        );
        assert!(status.latency_ms.is_some());
        assert_eq!(server.hit_count(), 1);
    }

    #[test]
    fn probe_does_not_follow_cross_port_redirect() {
        let mut canary = TestHttpServer::spawn(
            b"HTTP/1.1 200 OK\r\nConnection: close\r\nContent-Length: 0\r\n\r\n".to_vec(),
        );
        let redirect_response = format!(
            "HTTP/1.1 302 Found\r\nLocation: http://127.0.0.1:{}/secret\r\nConnection: close\r\nContent-Length: 0\r\n\r\n",
            canary.port
        );
        let mut agent_server = TestHttpServer::spawn(redirect_response.into_bytes());

        let checker = HealthChecker::new(
            Arc::new(RwLock::new(HealthStore::new())),
            Duration::from_secs(5),
        );
        let agent = fixture_gateway_agent();
        let status =
            checker.probe_agent(&agent, &[agent_server.port], None, AgentRole::Gateway, None);
        agent_server.stop();
        canary.stop();

        assert_eq!(
            status.status,
            AgentHealthState::Healthy,
            "redirecting agent should be Healthy without following Location: {}",
            status.error_message.unwrap_or_default()
        );
        assert!(status.latency_ms.is_some());
        assert_eq!(agent_server.hit_count(), 1);
        assert_eq!(
            canary.hit_count(),
            0,
            "probe_url must never follow redirects to another host or port"
        );
    }

    /// `/proc/<pid>/stat` embeds the process name in parentheses, and the
    /// kernel allows non-UTF-8 bytes in a name; `read_to_string` used to
    /// reject the whole file, losing the ASCII ppid behind the name.
    #[test]
    fn read_ppid_from_survives_a_non_utf8_comm() {
        let dir = std::env::temp_dir().join(format!("agentsight_stat_{}", std::process::id()));
        std::fs::create_dir_all(&dir).expect("create temp dir");
        let stat_path = dir.join("stat");

        // "claude" plus an invalid UTF-8 continuation byte inside the parens.
        fs::write(
            &stat_path,
            b"4242 (claude\xa0) S 7 4242 4242 0 -1 4194560\n",
        )
        .expect("write non-UTF-8 stat");
        assert_eq!(read_ppid_from(&stat_path), Some(7));

        // Guard: an ordinary name keeps parsing as before.
        fs::write(&stat_path, b"4242 (node) S 1 4242 4242 0 -1 4194560\n")
            .expect("write ordinary stat");
        assert_eq!(read_ppid_from(&stat_path), Some(1));

        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn test_infer_agent_role_gateway_with_ports() {
        let mut map = HashMap::new();
        map.insert(1, "Codex".to_string());
        assert_eq!(
            infer_agent_role("Codex", &[8080], None, &map),
            AgentRole::Gateway
        );
    }

    #[test]
    fn test_infer_agent_role_codex_client_without_ports() {
        let map = HashMap::new();
        assert_eq!(
            infer_agent_role("Codex", &[], None, &map),
            AgentRole::Client
        );
    }

    #[test]
    fn test_infer_agent_role_worker_same_parent_name() {
        let mut map = HashMap::new();
        map.insert(1, "Hermes".to_string());
        assert_eq!(
            infer_agent_role("Hermes", &[], Some(1), &map),
            AgentRole::Worker
        );
    }

    #[test]
    fn test_infer_agent_role_gateway_different_parent_name() {
        let mut map = HashMap::new();
        map.insert(1, "Other".to_string());
        assert_eq!(
            infer_agent_role("Hermes", &[], Some(1), &map),
            AgentRole::Gateway
        );
    }

    #[test]
    fn test_infer_agent_role_gateway_no_parent() {
        let map = HashMap::new();
        assert_eq!(
            infer_agent_role("Hermes", &[], None, &map),
            AgentRole::Gateway
        );
    }

    // ── Tests for record_offline_agent_crashes (issue #1989 backup path) ──

    fn unique_tmp_dir(tag: &str) -> std::path::PathBuf {
        use std::sync::atomic::{AtomicU32, Ordering};
        static COUNTER: AtomicU32 = AtomicU32::new(0);
        let n = COUNTER.fetch_add(1, Ordering::SeqCst);
        let dir =
            std::env::temp_dir().join(format!("agentsight-hc-{}-{tag}-{n}", std::process::id()));
        let _ = std::fs::remove_dir_all(&dir);
        std::fs::create_dir_all(&dir).expect("create temp dir");
        dir
    }

    /// Build a checker wired to fresh temp stores plus one pending call for
    /// `pid`, mirroring the serve-mode setup in `run_server`.
    fn setup_checker(
        tag: &str,
        pid: i32,
    ) -> (
        std::path::PathBuf,
        HealthChecker,
        Arc<GenAISqliteStore>,
        Arc<InterruptionStore>,
    ) {
        let (dir, _store, checker, genai_store, istore) = setup_checker_with_store(tag, pid);
        (dir, checker, genai_store, istore)
    }

    /// Same, but hands back the health store so a test can assert what the
    /// checker left in it.
    #[allow(clippy::type_complexity)]
    fn setup_checker_with_store(
        tag: &str,
        pid: i32,
    ) -> (
        std::path::PathBuf,
        Arc<RwLock<HealthStore>>,
        HealthChecker,
        Arc<GenAISqliteStore>,
        Arc<InterruptionStore>,
    ) {
        let (dir, store, checker, genai, istore) = setup_empty_checker(tag);
        genai
            .insert_pending(&pending_call(tag, pid))
            .expect("insert_pending");
        (dir, store, checker, genai, istore)
    }

    #[allow(clippy::type_complexity)]
    fn setup_empty_checker(
        tag: &str,
    ) -> (
        std::path::PathBuf,
        Arc<RwLock<HealthStore>>,
        HealthChecker,
        Arc<GenAISqliteStore>,
        Arc<InterruptionStore>,
    ) {
        let dir = unique_tmp_dir(tag);
        let genai_store = Arc::new(
            GenAISqliteStore::new_with_path(
                &dir.join("genai_events.db"),
                crate::config::PeriodicStoragePolicy::default(),
            )
            .expect("genai store"),
        );
        let istore = Arc::new(
            InterruptionStore::new_with_path(&dir.join("interruption_events.db"))
                .expect("interruption store"),
        );
        let store = Arc::new(RwLock::new(HealthStore::new()));
        let checker = HealthChecker::new(Arc::clone(&store), Duration::from_secs(30))
            .with_interruption_store(Arc::clone(&istore))
            .with_genai_store(Arc::clone(&genai_store));
        (dir, store, checker, genai_store, istore)
    }

    fn pending_call(tag: &str, pid: i32) -> crate::storage::sqlite::genai::PendingCallInfo {
        crate::storage::sqlite::genai::PendingCallInfo {
            call_id: format!("hc-call-{tag}"),
            trace_id: None,
            conversation_id: None,
            session_id: None,
            start_timestamp_ns: 1_000_000_000,
            pid,
            process_name: "test".to_string(),
            agent_name: Some("cosh-core".to_string()),
            http_method: Some("POST".to_string()),
            http_path: Some("/v1/chat/completions".to_string()),
            input_messages: None,
            system_instructions: None,
            user_query: None,
            is_sse: false,
            model: Some("gpt-4".to_string()),
            provider: Some("openai".to_string()),
            call_kind: "main".to_string(),
            pending_origin: crate::storage::sqlite::genai::PendingOrigin::RequestCapture,
            pending_match_key: None,
        }
    }

    /// "We could not ask" is not "there were none". A failed pending-call query
    /// used to be read as a normal shutdown: no crash was recorded, and
    /// `remove_normal_exits` then erased the only trace of the agent from the
    /// store, while its LLM calls stayed `pending` forever.
    #[test]
    fn a_failed_pending_query_keeps_the_offline_entry() {
        let dir = unique_tmp_dir("pending-query-failure");
        let db = dir.join("foreign.db");
        // A database whose `genai_events` has none of the columns the lookup
        // needs — the shape a foreign or legacy file has — so the query fails
        // the way a real migration gap or a locked file does.
        rusqlite::Connection::open(&db)
            .expect("fixture connection")
            .execute_batch("CREATE TABLE genai_events (id INTEGER PRIMARY KEY);")
            .expect("fixture schema");
        let genai =
            Arc::new(GenAISqliteStore::open_read_only_existing(&db).expect("foreign store"));

        let health = Arc::new(RwLock::new(HealthStore::new()));
        let pid = 2_000_000_001;
        health.write().unwrap().update(pid, offline_status(pid));
        let checker = HealthChecker::new(Arc::clone(&health), Duration::from_secs(30))
            .with_interruption_store(Arc::new(
                InterruptionStore::new_with_path(&dir.join("interruption_events.db"))
                    .expect("interruption store"),
            ))
            .with_genai_store(genai);

        checker.record_offline_agent_crashes(&[offline_status(pid)]);

        assert!(
            health
                .read()
                .unwrap()
                .all_agents()
                .iter()
                .any(|entry| entry.pid == pid),
            "an undecided entry must not be erased from the store"
        );

        let _ = std::fs::remove_dir_all(&dir);
    }

    /// The guard for the fix above: a query that succeeds and finds nothing is
    /// still a normal shutdown, so the entry is removed as before.
    #[test]
    fn an_empty_pending_answer_still_reports_a_normal_shutdown() {
        let dir = unique_tmp_dir("pending-query-empty");
        let genai = Arc::new(
            GenAISqliteStore::new_with_path(
                &dir.join("genai_events.db"),
                crate::config::PeriodicStoragePolicy::default(),
            )
            .expect("genai store"),
        );
        let health = Arc::new(RwLock::new(HealthStore::new()));
        let pid = 2_000_000_002;
        health.write().unwrap().update(pid, offline_status(pid));
        let checker = HealthChecker::new(Arc::clone(&health), Duration::from_secs(30))
            .with_interruption_store(Arc::new(
                InterruptionStore::new_with_path(&dir.join("interruption_events.db"))
                    .expect("interruption store"),
            ))
            .with_genai_store(genai);

        checker.record_offline_agent_crashes(&[offline_status(pid)]);

        assert!(
            !health
                .read()
                .unwrap()
                .all_agents()
                .iter()
                .any(|entry| entry.pid == pid),
            "a decided normal shutdown must still be removed"
        );

        let _ = std::fs::remove_dir_all(&dir);
    }

    fn offline_status(pid: u32) -> AgentHealthStatus {
        AgentHealthStatus {
            pid,
            agent_name: "CoshNG".to_string(),
            category: "cli".to_string(),
            exe_path: "/usr/bin/cosh-core".to_string(),
            workspace_path: None,
            ports: vec![],
            status: AgentHealthState::Offline,
            last_check_time: now_ms(),
            latency_ms: None,
            error_message: None,
            restart_cmd: None,
            offline_since: Some(now_ms()),
            role: AgentRole::Client,
            parent_pid: None,
            has_crash: false,
        }
    }

    /// `workspace_path` is the documented default protection scope, so it must
    /// resolve through the configurable procfs root like `read_ppid` does;
    /// hardcoding `/proc` reports the observer namespace's unrelated process.
    #[test]
    fn read_workspace_path_resolves_through_the_given_root() {
        let root = unique_tmp_dir("workspace-root");
        let pid = 2_000_000_000;
        let workspace = root.join("workspace");
        std::fs::create_dir_all(&workspace).expect("create workspace dir");
        let pid_dir = root.join(pid.to_string());
        std::fs::create_dir_all(&pid_dir).expect("create pid dir");
        std::os::unix::fs::symlink(&workspace, pid_dir.join("cwd")).expect("symlink cwd");

        assert_eq!(
            read_workspace_path_from(&root, pid).as_deref(),
            workspace.to_str()
        );

        let _ = std::fs::remove_dir_all(&root);
    }

    /// A working directory whose name holds non-UTF-8 bytes is legal on Linux
    /// (an executable's name, a tree unpacked under a mismatched locale), and
    /// `workspace_path` is the documented default protection scope: the
    /// dashboard seeds its protection dialog from it and the enforcement API
    /// answers `workspace_unavailable` without it. `to_str` rejected exactly
    /// those targets, so the field went missing while `read_ppid_from` in this
    /// same file already tolerated the same class of non-UTF-8 procfs content.
    #[test]
    fn read_workspace_path_from_survives_a_non_utf8_cwd() {
        use std::ffi::OsStr;
        use std::os::unix::ffi::OsStrExt;

        let root = unique_tmp_dir("workspace-non-utf8");
        let pid = 2_000_000_003;
        let workspace = root.join(OsStr::from_bytes(b"project-\xff"));
        std::fs::create_dir_all(&workspace).expect("create workspace dir");
        let pid_dir = root.join(pid.to_string());
        std::fs::create_dir_all(&pid_dir).expect("create pid dir");
        std::os::unix::fs::symlink(&workspace, pid_dir.join("cwd")).expect("symlink cwd");

        assert_eq!(
            read_workspace_path_from(&root, pid).as_deref(),
            Some(workspace.to_string_lossy().as_ref())
        );

        let _ = std::fs::remove_dir_all(&root);
    }

    #[test]
    fn reports_current_process_workspace() {
        let expected = std::env::current_dir()
            .expect("current directory")
            .canonicalize()
            .expect("canonical current directory");
        assert_eq!(
            read_workspace_path(std::process::id()).as_deref(),
            expected.to_str()
        );
    }

    fn list_crash_events(
        istore: &InterruptionStore,
    ) -> Vec<crate::storage::sqlite::interruption::InterruptionRecord> {
        istore
            .list(0, i64::MAX, None, Some("agent_crash"), None, None, 100)
            .expect("list interruptions")
    }

    #[test]
    fn mixed_exit_keeps_clean_pid_pending() {
        check_mixed_pending_siblings(false);
    }

    #[test]
    fn mixed_exit_dedups_trace_sibling_in_pending_branch() {
        check_mixed_pending_siblings(true);
    }

    fn check_mixed_pending_siblings(trace_dedup_low: bool) {
        let (dir, store, checker, genai, istore) = setup_empty_checker("mixed-pending");
        let killed_low = 4_100_020_i32;
        let killed_high = 4_100_021_i32;
        let clean = 4_100_022_i32;
        let offline = [
            offline_status(killed_low as u32),
            offline_status(killed_high as u32),
            offline_status(clean as u32),
        ];
        for (entry, conv, raw) in [
            (&offline[0], "conv-low", 0x9),
            (&offline[1], "conv-high", 0x9),
            (&offline[2], "conv-clean", 0),
        ] {
            let pid = entry.pid as i32;
            store.write().unwrap().update(entry.pid, entry.clone());
            istore.record_process_exit(pid, raw).unwrap();
            genai
                .insert_pending(&crate::storage::sqlite::genai::PendingCallInfo {
                    conversation_id: Some(conv.into()),
                    ..pending_call(conv, pid)
                })
                .unwrap();
        }
        let trace_event = InterruptionEvent::new(
            InterruptionType::AgentCrash,
            None,
            None,
            Some("conv-low".into()),
            None,
            Some(killed_low),
            Some(offline[0].agent_name.clone()),
            (now_ms() as i64) * 1_000_000,
            None,
        );
        if trace_dedup_low {
            istore.insert(&trace_event).unwrap();
        }

        checker.record_offline_agent_crashes(&offline);

        let events = list_crash_events(&istore);
        assert_eq!(events.len(), 2);
        let low_ev = events
            .iter()
            .find(|e| e.conversation_id.as_deref() == Some("conv-low"))
            .expect("conv-low crash event");
        let high_ev = events
            .iter()
            .find(|e| e.conversation_id.as_deref() == Some("conv-high"))
            .expect("conv-high crash event");
        assert!(
            events
                .iter()
                .all(|e| e.conversation_id.as_deref() != Some("conv-clean"))
        );
        assert_eq!(low_ev.pid, Some(i64::from(killed_low)));
        assert_eq!(high_ev.pid, Some(i64::from(killed_high)));
        if trace_dedup_low {
            assert_eq!(low_ev.interruption_id, trace_event.interruption_id);
        } else {
            let detail_low: serde_json::Value =
                serde_json::from_str(low_ev.detail.as_deref().unwrap()).unwrap();
            assert_eq!(detail_low["pid"], killed_low);
            assert_eq!(detail_low["signal"], 9);
        }
        let detail_high: serde_json::Value =
            serde_json::from_str(high_ev.detail.as_deref().unwrap()).unwrap();
        assert_eq!(detail_high["pid"], killed_high);
        assert_eq!(detail_high["signal"], 9);

        let pending_clean = genai.list_pending_for_pids(&[clean]).unwrap();
        assert_eq!(pending_clean.len(), 1);
        assert_eq!(pending_clean[0].0, "hc-call-conv-clean");
        assert!(
            genai
                .list_pending_for_pids(&[killed_low, killed_high])
                .unwrap()
                .is_empty()
        );

        let db = rusqlite::Connection::open(dir.join("genai_events.db")).unwrap();
        for call_id in ["hc-call-conv-low", "hc-call-conv-high"] {
            let status: String = db
                .query_row(
                    "SELECT status FROM genai_events WHERE call_id = ?1",
                    [call_id],
                    |row| row.get(0),
                )
                .unwrap();
            assert_eq!(status, "interrupted");
        }

        let mut remaining_pids: Vec<u32> = store
            .read()
            .unwrap()
            .all_agents()
            .into_iter()
            .map(|agent| {
                assert!(agent.has_crash);
                agent.pid
            })
            .collect();
        remaining_pids.sort_unstable();
        assert_eq!(remaining_pids, vec![killed_low as u32, killed_high as u32]);
        let _ = std::fs::remove_dir_all(dir);
    }

    #[test]
    fn clean_pending_ignores_recorded_sibling_and_recycled_pid_crash() {
        let (dir, store, checker, genai, istore) = setup_empty_checker("mixed-empty");
        let killed = 4_100_020_i32;
        let clean = 4_100_021_i32;
        let offline = [offline_status(killed as u32), offline_status(clean as u32)];
        for (entry, conv, raw) in [
            (&offline[0], "conv-kill", 0x9),
            (&offline[1], "conv-clean", 0),
        ] {
            let pid = entry.pid as i32;
            store.write().unwrap().update(entry.pid, entry.clone());
            istore.record_process_exit(pid, raw).unwrap();
            genai
                .insert_pending(&crate::storage::sqlite::genai::PendingCallInfo {
                    conversation_id: Some(conv.into()),
                    ..pending_call(conv, pid)
                })
                .unwrap();
        }
        let now_ns = (now_ms() as i64) * 1_000_000;
        let trace_event = InterruptionEvent::new(
            InterruptionType::AgentCrash,
            None,
            None,
            Some("conv-kill".into()),
            None,
            Some(killed),
            Some(offline[0].agent_name.clone()),
            now_ns,
            None,
        );
        istore.insert(&trace_event).unwrap();
        assert_eq!(
            genai
                .mark_pending_interrupted_for_pid(killed, "agent_crash")
                .unwrap(),
            1
        );
        // Simulate a recycled PID within 120s that still has a recent crash row.
        let recycled_crash = InterruptionEvent::new(
            InterruptionType::AgentCrash,
            None,
            None,
            Some("conv-stale".into()),
            None,
            Some(clean),
            Some(offline[1].agent_name.clone()),
            now_ns,
            None,
        );
        istore.insert(&recycled_crash).unwrap();

        checker.record_offline_agent_crashes(&offline);

        let events = list_crash_events(&istore);
        assert_eq!(events.len(), 2);
        assert!(
            events
                .iter()
                .all(|e| e.conversation_id.as_deref() != Some("conv-clean"))
        );
        let pending = genai.list_pending_for_pids(&[clean]).unwrap();
        assert_eq!(pending.len(), 1);
        assert_eq!(pending[0].0, "hc-call-conv-clean");

        let remaining = store.read().unwrap().all_agents();
        assert_eq!(remaining.len(), 1);
        assert_eq!(remaining[0].pid, killed as u32);
        assert!(remaining[0].has_crash);
        let _ = std::fs::remove_dir_all(dir);
    }

    #[test]
    fn deferred_retry_skips_confirmed_clean_sibling() {
        let (dir, store, checker, _genai, istore) = setup_empty_checker("deferred-clean");
        let killed = 4_100_024_i32;
        let clean = 4_100_025_i32;
        let offline = [offline_status(killed as u32), offline_status(clean as u32)];
        for (entry, raw) in [(&offline[0], 0x9), (&offline[1], 0)] {
            store.write().unwrap().update(entry.pid, entry.clone());
            istore.record_process_exit(entry.pid as i32, raw).unwrap();
        }
        let db = rusqlite::Connection::open(dir.join("genai_events.db")).unwrap();
        db.execute_batch("DROP TABLE genai_events;").unwrap();
        drop(db);

        checker.record_offline_agent_crashes(&offline);

        let deferred = checker.deferred_offline.lock().unwrap();
        assert_eq!(deferred.len(), 1);
        assert_eq!(deferred[0].pid, killed as u32);
        drop(deferred);
        let _ = std::fs::remove_dir_all(dir);
    }

    #[test]
    fn test_offline_with_pending_and_clean_exit_record_skips_agent_crash() {
        // PID large enough to never collide with dmesg OOM records.
        let pid = 4_100_001;
        let (dir, checker, genai_store, istore) = setup_checker("clean", pid);

        // trace mode recorded a clean exit (exit 0 → raw 0x0) for this pid
        istore.record_process_exit(pid, 0x0).expect("record exit");

        checker.record_offline_agent_crashes(&[offline_status(pid as u32)]);

        assert!(
            list_crash_events(&istore).is_empty(),
            "clean exit recorded by trace must not be re-reported as agent_crash"
        );
        // Pending call must stay pending: marking it interrupted would pollute
        // grader root_cause attribution just like the crash event itself.
        assert_eq!(
            genai_store
                .list_pending_for_pids(&[pid])
                .expect("list pending")
                .len(),
            1,
            "pending call must not be marked interrupted on clean exit"
        );

        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn test_offline_with_pending_and_sigterm_reap_record_skips_agent_crash() {
        let pid = 4_100_004;
        let (dir, checker, genai_store, istore) = setup_checker("sigterm", pid);

        // Trace mode recorded a graceful SIGTERM reap (raw 0x0f) for this pid:
        // the checker backup path must not re-report it as a crash.
        istore.record_process_exit(pid, 0x0f).expect("record exit");

        checker.record_offline_agent_crashes(&[offline_status(pid as u32)]);

        assert!(
            list_crash_events(&istore).is_empty(),
            "SIGTERM reap recorded by trace must not be re-reported as agent_crash"
        );
        assert_eq!(
            genai_store
                .list_pending_for_pids(&[pid])
                .expect("list pending")
                .len(),
            1,
            "pending call must not be marked interrupted on graceful reap"
        );

        let _ = std::fs::remove_dir_all(&dir);
    }

    /// Trace mode records the crash itself and then marks the dying pid's
    /// in-flight calls `interrupted` (`record_agent_crash_interruptions` →
    /// `mark_pending_interrupted_for_pid`), so the 30 s health scan that runs
    /// afterwards finds no pending row for that pid. An empty pending lookup is
    /// therefore not proof of a graceful shutdown: reading it as one leaves the
    /// entry with `has_crash == false`, and `remove_normal_exits` then drops it,
    /// hiding the crash from the health page badge and the crash notifier.
    #[test]
    fn trace_recorded_crash_survives_the_empty_pending_lookup() {
        let pid = 4_100_006;
        let (dir, store, checker, genai_store, istore) =
            setup_checker_with_store("trace-crash", pid);
        store
            .write()
            .unwrap()
            .update(pid as u32, offline_status(pid as u32));

        // What trace mode leaves behind: a recent agent_crash row plus an
        // interrupted (no longer pending) call for the same pid.
        istore
            .insert(&crate::interruption::InterruptionEvent::new(
                crate::interruption::InterruptionType::AgentCrash,
                Some("sess-1".to_string()),
                None,
                Some("conv-1".to_string()),
                Some("hc-call-trace-crash".to_string()),
                Some(pid),
                Some("cosh-core".to_string()),
                (now_ms() as i64) * 1_000_000,
                None,
            ))
            .expect("insert crash event");
        genai_store
            .mark_pending_interrupted_for_pid(pid, "agent_crash")
            .expect("mark interrupted");
        assert!(
            genai_store
                .list_pending_for_pids(&[pid])
                .expect("list pending")
                .is_empty(),
            "trace mode must leave nothing pending for the checker to see"
        );

        checker.record_offline_agent_crashes(&[offline_status(pid as u32)]);

        let kept = store
            .read()
            .unwrap()
            .all_agents()
            .into_iter()
            .find(|agent| agent.pid == pid as u32)
            .expect("a trace-recorded crash must keep its offline entry");
        assert!(
            kept.has_crash,
            "the entry must stay marked as a crash so the health page and the notifier surface it"
        );

        // Control: without a crash record and without pending calls the entry
        // is still a normal exit and must be removed.
        let quiet_pid = 4_100_007;
        store
            .write()
            .unwrap()
            .update(quiet_pid as u32, offline_status(quiet_pid as u32));
        checker.record_offline_agent_crashes(&[offline_status(quiet_pid as u32)]);
        assert!(
            !store
                .read()
                .unwrap()
                .all_agents()
                .iter()
                .any(|agent| agent.pid == quiet_pid as u32),
            "a real normal exit must still leave the health store"
        );

        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn test_offline_with_pending_and_sigterm_non_worker_still_records_agent_crash() {
        let pid = 4_100_005;
        let (dir, checker, _genai_store, istore) = setup_checker("sigterm-nonworker", pid);

        // A non-worker agent (Codex) interrupted by SIGTERM is not eligible for
        // the graceful-reap exemption; the checker backup path must record it.
        istore.record_process_exit(pid, 0x0f).expect("record exit");
        let mut status = offline_status(pid as u32);
        status.agent_name = "Codex".to_string();

        checker.record_offline_agent_crashes(&[status]);

        assert_eq!(
            list_crash_events(&istore).len(),
            1,
            "SIGTERM on a non-worker agent must still be recorded as agent_crash"
        );

        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn test_offline_with_pending_and_no_exit_record_still_records_agent_crash() {
        let pid = 4_100_002;
        let (dir, checker, genai_store, istore) = setup_checker("norec", pid);

        // No process_exits record: trace did not observe this exit, so the
        // historical fallback (offline + pending → crash) must be preserved.
        checker.record_offline_agent_crashes(&[offline_status(pid as u32)]);

        let events = list_crash_events(&istore);
        assert_eq!(events.len(), 1, "fallback path must still record the crash");
        let detail: serde_json::Value =
            serde_json::from_str(events[0].detail.as_deref().expect("detail json"))
                .expect("parse detail");
        assert_eq!(detail["pid"], pid);
        // Exit status is unknown here — fields must be omitted, not fabricated.
        assert!(detail.get("exit_code").is_none());
        assert!(
            genai_store
                .list_pending_for_pids(&[pid])
                .expect("list pending")
                .is_empty(),
            "fallback path must mark the pending call as interrupted"
        );

        let _ = std::fs::remove_dir_all(&dir);
    }

    /// One agent pid can serve several conversations (OpenClaw is a single
    /// gateway pid). Each conversation needs its own agent_crash event:
    /// the trace dedup guard must only see pre-existing events, not the rows
    /// this loop just inserted, or every conversation after the first is left
    /// with interrupted calls and no parent event.
    #[test]
    fn test_offline_multi_conversation_records_one_crash_event_each() {
        let pid = 4_100_006;
        let (dir, checker, genai_store, istore) = setup_checker("multiconv", pid);
        // Second in-flight call on the same pid, in a different conversation.
        let info = crate::storage::sqlite::genai::PendingCallInfo {
            call_id: "hc-call-multiconv-b".to_string(),
            trace_id: None,
            conversation_id: Some("conv-b".to_string()),
            session_id: Some("sess-b".to_string()),
            start_timestamp_ns: 2_000_000_000,
            pid,
            process_name: "test".to_string(),
            agent_name: Some("cosh-core".to_string()),
            http_method: Some("POST".to_string()),
            http_path: Some("/v1/chat/completions".to_string()),
            input_messages: None,
            system_instructions: None,
            user_query: None,
            is_sse: false,
            model: Some("gpt-4".to_string()),
            provider: Some("openai".to_string()),
            call_kind: "main".to_string(),
            pending_origin: crate::storage::sqlite::genai::PendingOrigin::RequestCapture,
            pending_match_key: None,
        };
        genai_store
            .insert_pending(&info)
            .expect("insert second pending");

        checker.record_offline_agent_crashes(&[offline_status(pid as u32)]);

        let events = list_crash_events(&istore);
        let conversations: HashSet<Option<String>> =
            events.iter().map(|e| e.conversation_id.clone()).collect();
        assert_eq!(
            events.len(),
            2,
            "multi-conversation agent needs one agent_crash per conversation, got {conversations:?}"
        );
        assert!(
            conversations.contains(&Some("conv-b".to_string())),
            "the second conversation must get its own event, got {conversations:?}"
        );
        assert!(
            genai_store
                .list_pending_for_pids(&[pid])
                .expect("list pending")
                .is_empty(),
            "all pending calls of the dead pid must be interrupted"
        );

        let _ = std::fs::remove_dir_all(&dir);
    }

    /// A multi-process agent (Cosh parent + worker) shares one offline group.
    /// Trace mode records its crash under whichever pid it observed dying —
    /// the parent here — while the group's representative is the worker (the
    /// largest pid). The dedup guard used to consult the representative only,
    /// so the backup path wrote a second agent_crash event for the very
    /// conversation trace had already covered, breaking the "at most one
    /// event per (agent, session, conversation) triple" contract this method
    /// documents.
    #[test]
    fn trace_recorded_crash_under_a_sibling_pid_dedups_the_backup_path() {
        let parent = 4_100_012_i32;
        let worker = 4_100_013_i32;
        let dir = unique_tmp_dir("sibling-crash");
        let genai_store = Arc::new(
            GenAISqliteStore::new_with_path(
                &dir.join("genai_events.db"),
                crate::config::PeriodicStoragePolicy::default(),
            )
            .expect("genai store"),
        );
        let istore = Arc::new(
            InterruptionStore::new_with_path(&dir.join("interruption_events.db"))
                .expect("interruption store"),
        );
        // The worker's in-flight call belongs to the conversation whose crash
        // trace recorded under the parent.
        genai_store
            .insert_pending(&crate::storage::sqlite::genai::PendingCallInfo {
                call_id: "hc-call-sibling-crash".to_string(),
                trace_id: None,
                conversation_id: Some("conv-a".to_string()),
                session_id: Some("sess-a".to_string()),
                start_timestamp_ns: 1_000_000_000,
                pid: worker,
                process_name: "test".to_string(),
                agent_name: Some("cosh-core".to_string()),
                http_method: Some("POST".to_string()),
                http_path: Some("/v1/chat/completions".to_string()),
                input_messages: None,
                system_instructions: None,
                user_query: None,
                is_sse: false,
                model: Some("gpt-4".to_string()),
                provider: Some("openai".to_string()),
                call_kind: "main".to_string(),
                pending_origin: crate::storage::sqlite::genai::PendingOrigin::RequestCapture,
                pending_match_key: None,
            })
            .expect("insert_pending");

        // Trace mode already recorded the crash under the PARENT pid.
        istore
            .insert(&crate::interruption::InterruptionEvent::new(
                crate::interruption::InterruptionType::AgentCrash,
                Some("sess-a".to_string()),
                None,
                Some("conv-a".to_string()),
                Some("hc-call-sibling-crash".to_string()),
                Some(parent),
                Some("cosh-core".to_string()),
                (now_ms() as i64) * 1_000_000,
                None,
            ))
            .expect("insert the trace-recorded crash");

        let store = Arc::new(RwLock::new(HealthStore::new()));
        let checker = HealthChecker::new(Arc::clone(&store), Duration::from_secs(30))
            .with_interruption_store(Arc::clone(&istore))
            .with_genai_store(Arc::clone(&genai_store));
        // Both pids go offline in the same scan, forming one group whose
        // representative is the worker.
        store
            .write()
            .unwrap()
            .update(parent as u32, offline_status(parent as u32));
        store
            .write()
            .unwrap()
            .update(worker as u32, offline_status(worker as u32));

        checker.record_offline_agent_crashes(&[
            offline_status(parent as u32),
            offline_status(worker as u32),
        ]);

        let events = list_crash_events(&istore);
        assert_eq!(
            events.len(),
            1,
            "a trace-recorded crash under a sibling pid must dedup the backup path"
        );
        // The worker's still-pending call must be marked interrupted — the
        // dedup skips the duplicate event, not the cleanup.
        assert!(
            genai_store
                .list_pending_for_pids(&[worker])
                .expect("list pending")
                .is_empty(),
            "the leftover pending call of the crashed worker must be interrupted"
        );
        // Both offline entries keep the crash flag for the health page and
        // the crash notifier.
        for entry in store.read().unwrap().all_agents() {
            assert!(
                entry.has_crash,
                "pid {} must keep its crash flag",
                entry.pid
            );
        }

        let _ = std::fs::remove_dir_all(&dir);
    }

    /// A trace event under one sibling must not suppress backup events for
    /// other conversations still pending in the same agent_name group.
    #[test]
    fn trace_recorded_crash_under_a_sibling_pid_preserves_other_conversations() {
        let parent = 4_100_014_i32;
        let worker = 4_100_015_i32;
        let dir = unique_tmp_dir("sibling-crash-multiconv");
        let genai_store = Arc::new(
            GenAISqliteStore::new_with_path(
                &dir.join("genai_events.db"),
                crate::config::PeriodicStoragePolicy::default(),
            )
            .expect("genai store"),
        );
        let istore = Arc::new(
            InterruptionStore::new_with_path(&dir.join("interruption_events.db"))
                .expect("interruption store"),
        );
        let pending_a = crate::storage::sqlite::genai::PendingCallInfo {
            call_id: "hc-call-sibling-multiconv-a".to_string(),
            trace_id: None,
            conversation_id: Some("conv-a".to_string()),
            session_id: Some("sess-a".to_string()),
            start_timestamp_ns: 1_000_000_000,
            pid: worker,
            process_name: "test".to_string(),
            agent_name: Some("cosh-core".to_string()),
            http_method: Some("POST".to_string()),
            http_path: Some("/v1/chat/completions".to_string()),
            input_messages: None,
            system_instructions: None,
            user_query: None,
            is_sse: false,
            model: Some("gpt-4".to_string()),
            provider: Some("openai".to_string()),
            call_kind: "main".to_string(),
            pending_origin: crate::storage::sqlite::genai::PendingOrigin::RequestCapture,
            pending_match_key: None,
        };
        genai_store
            .insert_pending(&pending_a)
            .expect("insert first pending");
        let pending_b = crate::storage::sqlite::genai::PendingCallInfo {
            call_id: "hc-call-sibling-multiconv-b".to_string(),
            conversation_id: Some("conv-b".to_string()),
            session_id: Some("sess-b".to_string()),
            start_timestamp_ns: 2_000_000_000,
            ..pending_a
        };
        genai_store
            .insert_pending(&pending_b)
            .expect("insert second pending");

        istore
            .insert(&crate::interruption::InterruptionEvent::new(
                crate::interruption::InterruptionType::AgentCrash,
                Some("sess-a".to_string()),
                None,
                Some("conv-a".to_string()),
                None,
                Some(parent),
                Some("cosh-core".to_string()),
                (now_ms() as i64) * 1_000_000,
                None,
            ))
            .expect("insert the trace-recorded crash");

        let store = Arc::new(RwLock::new(HealthStore::new()));
        let checker = HealthChecker::new(Arc::clone(&store), Duration::from_secs(30))
            .with_interruption_store(Arc::clone(&istore))
            .with_genai_store(Arc::clone(&genai_store));
        store
            .write()
            .unwrap()
            .update(parent as u32, offline_status(parent as u32));
        store
            .write()
            .unwrap()
            .update(worker as u32, offline_status(worker as u32));

        checker.record_offline_agent_crashes(&[
            offline_status(parent as u32),
            offline_status(worker as u32),
        ]);

        let events = list_crash_events(&istore);
        let conversations: HashSet<Option<String>> =
            events.iter().map(|e| e.conversation_id.clone()).collect();
        assert_eq!(
            events.len(),
            2,
            "trace must dedup conv-a without suppressing conv-b, got {conversations:?}"
        );
        assert_eq!(conversations.len(), 2, "each conversation needs one event");
        assert!(conversations.contains(&Some("conv-a".to_string())));
        assert!(conversations.contains(&Some("conv-b".to_string())));
        assert!(
            genai_store
                .list_pending_for_pids(&[parent, worker])
                .expect("list pending")
                .is_empty(),
            "dedup skips duplicate events, not pending-call cleanup"
        );
        for entry in store.read().unwrap().all_agents() {
            assert!(
                entry.has_crash,
                "pid {} must keep its crash flag",
                entry.pid
            );
        }

        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn test_offline_with_pending_and_sigkill_exit_record_records_crash_with_detail() {
        let pid = 4_100_003;
        let (dir, checker, genai_store, istore) = setup_checker("sigkill", pid);

        // SIGKILL → raw 0x9 (measured on a real kernel): not a clean exit,
        // so the checker must behave exactly as before the #1989 fix.
        istore.record_process_exit(pid, 0x9).expect("record exit");

        checker.record_offline_agent_crashes(&[offline_status(pid as u32)]);

        let events = list_crash_events(&istore);
        assert_eq!(events.len(), 1, "SIGKILL must still be recorded as crash");
        let detail: serde_json::Value =
            serde_json::from_str(events[0].detail.as_deref().expect("detail json"))
                .expect("parse detail");
        assert_eq!(detail["signal"], 9);
        assert_eq!(detail["exit_code"], 0);
        assert_eq!(detail["core_dump"], false);
        assert!(
            genai_store
                .list_pending_for_pids(&[pid])
                .expect("list pending")
                .is_empty(),
            "crash path must mark the pending call as interrupted"
        );

        let _ = std::fs::remove_dir_all(&dir);
    }

    /// A `dmesg` stand-in reporting an OOM kill of the fixture pid just now,
    /// in the `dmesg -T` wall-clock format `was_pid_oom_killed` parses. The
    /// second line covers the control pid whose exit trace recorded as clean.
    const FAKE_DMESG_IDLE_OOM: &str = r#"#!/bin/sh
printf '[%s] Out of memory: Killed process 4100009 (cosh-core) total-vm:1024kB\n' "$(date '+%a %b %e %T %Y')"
printf '[%s] Out of memory: Killed process 4100011 (cosh-core) total-vm:1024kB\n' "$(date '+%a %b %e %T %Y')"
"#;

    /// An OOM kill of an agent that had no in-flight call when it died is an
    /// `agent_crash` with `oom: true` — the documented trigger ("or a `dmesg`
    /// scan shows it was OOM-killed") and the rule the startup recovery
    /// applies to a known agent comm. Neither live path reported it before:
    /// trace's exit path records a crash only for a pid that still has pending
    /// calls, and `recover_oom_events` runs at a trace startup, so on a
    /// serve-only host the kill left no event and the health entry was erased
    /// as a normal exit.
    #[cfg(unix)]
    #[test]
    fn an_oom_killed_agent_without_pending_calls_is_recorded_as_a_crash() {
        const CHILD: &str = "AGENTSIGHT_HEALTH_OOM_IDLE_CHILD";
        let fake_dir = std::env::temp_dir().join(format!(
            "agentsight-fake-dmesg-oom-idle-{}",
            std::process::id()
        ));

        if std::env::var_os(CHILD).is_none() {
            std::fs::create_dir_all(&fake_dir).expect("create fake dmesg directory");
            let script = fake_dir.join("dmesg");
            std::fs::write(&script, FAKE_DMESG_IDLE_OOM).expect("write fake dmesg");
            {
                use std::os::unix::fs::PermissionsExt;
                std::fs::set_permissions(&script, std::fs::Permissions::from_mode(0o755))
                    .expect("make fake dmesg executable");
            }
            let path_var = format!(
                "{}:{}",
                fake_dir.display(),
                std::env::var("PATH").unwrap_or_default()
            );
            let output = std::process::Command::new(std::env::current_exe().expect("test binary"))
                .args([
                    "--exact",
                    "health::checker::tests::an_oom_killed_agent_without_pending_calls_is_recorded_as_a_crash",
                    "--nocapture",
                ])
                .env(CHILD, "1")
                .env("PATH", path_var)
                .output()
                .expect("re-exec the test binary");
            let _ = std::fs::remove_dir_all(&fake_dir);
            let stdout = String::from_utf8_lossy(&output.stdout);
            assert!(
                output.status.success() && stdout.contains("1 passed"),
                "child test did not pass: {:?}\n{stdout}\n{}",
                output.status,
                String::from_utf8_lossy(&output.stderr)
            );
            return;
        }

        // The fake `dmesg` is first on PATH, so the pid it names is OOM-killed.
        let dir = unique_tmp_dir("oom-idle");
        let genai_store = Arc::new(
            GenAISqliteStore::new_with_path(
                &dir.join("genai_events.db"),
                crate::config::PeriodicStoragePolicy::default(),
            )
            .expect("genai store"),
        );
        let istore = Arc::new(
            InterruptionStore::new_with_path(&dir.join("interruption_events.db"))
                .expect("interruption store"),
        );
        let store = Arc::new(RwLock::new(HealthStore::new()));
        let checker = HealthChecker::new(Arc::clone(&store), Duration::from_secs(30))
            .with_interruption_store(Arc::clone(&istore))
            .with_genai_store(Arc::clone(&genai_store));

        let oom_pid = 4_100_009;
        let clean_pid = 4_100_011;
        let quiet_pid = 4_100_012;
        // One agent name per pid: the checker decides a whole agent group at
        // once, so three pids under one name would share a single verdict.
        let status = |pid: i32, name: &str| {
            let mut status = offline_status(pid as u32);
            status.agent_name = name.to_string();
            status
        };
        for (pid, name) in [
            (oom_pid, "OomIdle"),
            (clean_pid, "CleanExit"),
            (quiet_pid, "QuietExit"),
        ] {
            store.write().unwrap().update(pid as u32, status(pid, name));
        }
        // Trace confirmed the second pid's exit as clean: that must outrank a
        // recycled pid number appearing in dmesg.
        istore
            .record_process_exit(clean_pid, 0x0)
            .expect("record clean exit");

        checker.record_offline_agent_crashes(&[
            status(oom_pid, "OomIdle"),
            status(clean_pid, "CleanExit"),
            status(quiet_pid, "QuietExit"),
        ]);

        let events = list_crash_events(&istore);
        assert_eq!(
            events.len(),
            1,
            "an OOM-killed agent with no in-flight call must still be one crash"
        );
        let detail: serde_json::Value =
            serde_json::from_str(events[0].detail.as_deref().expect("detail json"))
                .expect("parse detail");
        assert_eq!(detail["pid"], oom_pid);
        assert_eq!(detail["oom"], true);
        assert_eq!(detail["source"], "healthchecker+dmesg");

        let agents = store.read().unwrap().all_agents();
        let kept = agents
            .iter()
            .find(|agent| agent.pid == oom_pid as u32)
            .expect("the OOM-killed entry must stay for the health page");
        assert!(kept.has_crash, "the entry must carry the crash marker");
        assert!(
            !agents.iter().any(|agent| agent.pid == clean_pid as u32),
            "a trace-confirmed clean exit is not a crash, even when dmesg names the pid"
        );
        assert!(
            !agents.iter().any(|agent| agent.pid == quiet_pid as u32),
            "a pid dmesg does not report is still a normal exit and must leave the store"
        );

        let _ = std::fs::remove_dir_all(&dir);
    }
}
