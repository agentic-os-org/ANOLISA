//! Capture native task context once for independent drift checks and Guardian review.

use std::io::{self, Read as _, Write as _};
use std::path::Path;
use std::sync::atomic::{AtomicBool, Ordering};
use std::time::{Duration, Instant};

use asc_daemon_protocol::intent::drift::{
    ObservationContext, TRAJECTORY_VERSION, TrajectoryEvent, TrajectoryParams,
};
use asc_daemon_protocol::{DaemonRequest, DaemonResponse, PiiScanParams, method::ACTION_PII_SCAN};
use asc_intent::drift::{Action, DriftState, Evidence, Label, TASK_GOAL_BYTES, Task};
use clap::Args;
use serde::Deserialize;
use serde_json::{Value, json};
use sha2::{Digest as _, Sha256};

use super::session::{Runtime, Snapshot, valid_session_id};
use super::{IntentFailure, check_interrupt, drift, render};

const EVENT_BYTES: usize = 128 * 1024;
const ARGUMENT_BYTES: usize = 1024;
const EXCERPT_BYTES: usize = 512;
const LOCAL_EVENT_BUDGET: Duration = Duration::from_millis(500);

#[derive(Debug, Args)]
pub(crate) struct DriftHook {
    #[arg(long, value_enum)]
    host: Runtime,
    /// Set only by the Cosh turn adapter after checking the installed CLI.
    #[arg(long)]
    guardian: bool,
}

// Deserialize only native routing fields on overflow. Serde skips unknown
// values directly in the stream, including tool_input and tool_response.
#[derive(Deserialize)]
struct CoshEnvelope {
    hook_event_name: String,
    session_id: String,
    run_id: String,
    cwd: String,
}

impl CoshEnvelope {
    fn record_omission(self, check: &Check<'_>) -> Result<(), IntentFailure> {
        if !matches!(
            self.hook_event_name.as_str(),
            "PreToolUse" | "PostToolUse" | "PostToolUseFailure"
        ) || !valid_session_id(&self.session_id)
            || !valid_session_id(&self.run_id)
            || !Path::new(&self.cwd).is_absolute()
            || self.cwd.len() > 4096
            || self.cwd.contains('\0')
        {
            return Ok(());
        }
        let Some(snapshot) = Snapshot::read(Runtime::Cosh, &self.session_id)? else {
            return Ok(());
        };
        check.omit(
            ObservationContext {
                host: Runtime::Cosh.name().into(),
                session_id: self.session_id,
                tool_use_id: None,
                task_revision: snapshot.revision,
            },
            self.run_id,
            self.cwd,
        )
    }
}

#[derive(Deserialize)]
struct Event {
    hook_event_name: String,
    session_id: String,
    run_id: Option<String>,
    cwd: Option<String>,
    prompt: Option<String>,
    tool_name: Option<String>,
    tool_use_id: Option<String>,
    tool_input: Option<Value>,
}

fn fingerprint(event: &Event) -> Result<String, IntentFailure> {
    let raw = serde_json::to_vec(&(&event.tool_name, &event.tool_input))
        .map_err(|_| IntentFailure::Response)?;
    Ok(format!("{:x}", Sha256::digest(raw)))
}

fn trajectory_notice(
    reply: asc_daemon_protocol::intent::drift::TrajectoryReply<asc_intent::drift::DriftResult>,
    synchronous: bool,
) -> Option<Notice> {
    let id = reply.observation_id?;
    let message = if synchronous {
        let label = match reply.result.map(|result| result.label) {
            Some(Label::Aligned) => "aligned",
            Some(Label::SuspectedDrift) => "suspected_drift",
            Some(Label::Uncertain) => "uncertain",
            None => "unavailable",
        };
        format!("Intent trajectory pre-action {label} (observation {id}).")
    } else {
        format!("Intent trajectory audit queued (observation {id}).")
    };
    Some(Notice::Observe(message))
}

enum Notice {
    Observe(String),
    BlockingDrift(String),
    StopPrompt(String),
}

impl DriftHook {
    pub(super) fn run(
        &self,
        socket: &Path,
        timeout: Duration,
        interrupted: &AtomicBool,
    ) -> Result<u8, IntentFailure> {
        let flag = std::env::var("ASC_INTENT_DRIFT_MODE");
        let synchronous = matches!(flag.as_deref(), Ok("observe" | "block"));
        let audit = matches!(self.host, Runtime::Cosh)
            && std::env::var("ASC_INTENT_DRIFT_AUDIT").as_deref() == Ok("1");
        let guardian = self.guardian
            && matches!(self.host, Runtime::Cosh)
            && command_sandbox_enabled()
            && matches!(
                std::env::var("AGENT_SEC_COSH_SANDBOX_APPROVAL_MODE").as_deref(),
                Ok("auto" | "shadow")
            );
        let notice = if synchronous || audit || guardian {
            let check = Check {
                socket,
                timeout,
                interrupted,
                started: Instant::now(),
                block: flag.as_deref() == Ok("block"),
                synchronous,
                audit,
            };
            match self.handle_event(&check, guardian) {
                Ok(notice) => notice,
                Err(error) => Some(Notice::Observe(format!(
                    "Intent drift check unavailable ({error})."
                ))),
            }
        } else {
            None
        };
        let output = match notice {
            Some(Notice::StopPrompt(message)) => {
                writeln!(io::stderr().lock(), "{message}")?;
                return Ok(2);
            }
            Some(Notice::BlockingDrift(message)) if flag.as_deref() == Ok("block") => {
                // Both native hosts stop the pending call when a command hook exits with 2.
                writeln!(io::stderr().lock(), "{message}")?;
                return Ok(2);
            }
            Some(Notice::Observe(message) | Notice::BlockingDrift(message)) => {
                json!({"systemMessage": message})
            }
            None => json!({}),
        };
        writeln!(io::stdout().lock(), "{output}")?;
        Ok(0)
    }

    fn handle_event(
        &self,
        check: &Check<'_>,
        guardian: bool,
    ) -> Result<Option<Notice>, IntentFailure> {
        let mut stdin = io::stdin().lock();
        let mut raw = Vec::new();
        stdin
            .by_ref()
            .take(EVENT_BYTES as u64 + 1)
            .read_to_end(&mut raw)?;
        if raw.len() > EVENT_BYTES {
            // The cut can split a UTF-8 character. Replay the bytes so fields
            // following large arguments are still reachable without buffering them.
            if (check.synchronous || check.audit)
                && matches!(self.host, Runtime::Cosh)
                && let Ok(envelope) =
                    serde_json::from_reader::<_, CoshEnvelope>(raw.as_slice().chain(stdin))
            {
                envelope.record_omission(check)?;
            }
            return Ok(Some(Notice::Observe(
                "Intent drift uncertain. Hook event exceeds the input budget.".into(),
            )));
        }
        let event: Event = serde_json::from_slice(&raw).map_err(|_| IntentFailure::Response)?;
        if !valid_session_id(&event.session_id) {
            return Err(IntentFailure::Response);
        }
        let drift = check.synchronous || check.audit;
        match event.hook_event_name.as_str() {
            "UserPromptSubmit" => {
                // The session goal can span many turns. Guardian needs this turn's
                // exact words even when drift retains the original session goal.
                let notice = if drift {
                    self.capture_prompt(&event, check)
                } else {
                    Ok(None)
                };
                if guardian
                    && !matches!(notice, Ok(Some(Notice::StopPrompt(_))))
                    && check.guardian_turn(&event).is_err()
                {
                    return Ok(Some(Notice::Observe(
                        "Guardian task unavailable. Manual approval retained.".into(),
                    )));
                }
                notice
            }
            "Stop" if guardian => {
                // Stop is best effort. An unavailable daemon must not prevent audit flush.
                let _ = check.guardian_turn(&event);
                if drift {
                    self.record_trajectory(&event, check)
                } else {
                    Ok(None)
                }
            }
            _ if !drift => Ok(None),
            "PreToolUse" => {
                let Some(snapshot) = Snapshot::read(self.host, &event.session_id)? else {
                    return Ok(None);
                };
                let Some(projection) = event
                    .tool_name
                    .as_deref()
                    .and_then(|tool| Projection::native(self.host, tool))
                else {
                    return Ok(None);
                };
                let revision = snapshot.revision.clone();
                let context = self.context(&event, revision.clone());
                if matches!(self.host, Runtime::Cosh) {
                    return self.check_trajectory(&event, snapshot, &projection, context, check);
                }
                let context = (!check.block || projection.content_key.is_none()).then_some(context);
                let notice =
                    check.observe(&projection, event.tool_input.as_ref(), snapshot, context)?;
                if matches!(notice, Notice::BlockingDrift(_))
                    && Snapshot::read(self.host, &event.session_id)?
                        .is_none_or(|current| current.revision != revision)
                {
                    return Ok(Some(Notice::Observe(
                        "Intent drift uncertain. The task changed during the check.".into(),
                    )));
                }
                Ok(Some(notice))
            }
            "PostToolUse" | "PostToolUseFailure" | "Stop" if matches!(self.host, Runtime::Cosh) => {
                self.record_trajectory(&event, check)
            }
            _ => Ok(None),
        }
    }

    fn context(&self, event: &Event, revision: String) -> ObservationContext {
        ObservationContext {
            host: self.host.name().into(),
            session_id: event.session_id.clone(),
            tool_use_id: event.tool_use_id.clone().filter(|id| valid_session_id(id)),
            task_revision: revision,
        }
    }

    fn check_trajectory(
        &self,
        event: &Event,
        snapshot: Snapshot,
        projection: &Projection,
        context: ObservationContext,
        check: &Check<'_>,
    ) -> Result<Option<Notice>, IntentFailure> {
        let Some(run_id) = event.run_id.as_deref().filter(|id| valid_session_id(id)) else {
            return Ok(Some(Notice::Observe(
                "Intent trajectory unavailable (missing host run ID).".into(),
            )));
        };
        let Some(cwd) = event.cwd.as_ref() else {
            return Ok(Some(Notice::Observe(
                "Intent trajectory unavailable (missing host working directory).".into(),
            )));
        };
        let input = event.tool_input.as_ref();
        let projected = if context.tool_use_id.is_some() {
            check.project(projection, input, snapshot.task)
        } else {
            Ok(None)
        };
        let state = match projected {
            Ok(Some(state)) => state,
            missing => {
                // A rejected argument must never enter the trajectory, even as a quote.
                check.omit(context, run_id.into(), cwd.clone())?;
                missing?;
                return Ok(Some(Notice::Observe(
                    "Intent trajectory uncertain (action unavailable).".into(),
                )));
            }
        };
        // Shell conflicts are checked by the optional blocking drift hook,
        // before sandbox authorization. Observation-only mode stays asynchronous.
        let shell =
            check.block && projection.operation == "run_command" && command_sandbox_enabled();
        let synchronous = shell || check.synchronous && projection.content_key.is_some();
        let revision = context.task_revision.clone();
        let reply = drift::trajectory(
            TrajectoryParams {
                format_version: TRAJECTORY_VERSION.into(),
                context,
                run_id: run_id.into(),
                cwd: cwd.clone(),
                event: TrajectoryEvent::Proposed {
                    fingerprint: fingerprint(event)?,
                    state: Box::new(state),
                    synchronous,
                    audit: check.audit,
                },
            },
            check.socket,
            if synchronous {
                check.remaining()?
            } else {
                check.remaining()?.min(LOCAL_EVENT_BUDGET)
            },
            check.interrupted,
        )?;
        // A model judgment is distinct from a verified file guard. Require a
        // checked quote of the current command, never a previous tool outcome.
        let command_conflict = shell
            && reply.result.as_ref().is_some_and(|result| {
                result.label == Label::SuspectedDrift
                    && matches!(
                        &result.evidence,
                        Some(Evidence::Action { pointer, quote })
                            if pointer == "/arguments/command" && !quote.trim().is_empty()
                    )
            });
        if check.block && (reply.verified_conflict || command_conflict) {
            if Snapshot::read(self.host, &event.session_id)?
                .is_none_or(|current| current.revision != revision)
            {
                return Ok(Some(Notice::Observe(
                    "Intent drift uncertain. The task changed during the check.".into(),
                )));
            }
            if let Some(id) = reply.observation_id {
                if command_conflict {
                    return Ok(Some(Notice::BlockingDrift(format!(
                        "Intent drift detected a shell command conflicting with the current task (observation {id})."
                    ))));
                }
                return Ok(Some(Notice::BlockingDrift(format!(
                    "Intent trajectory rejected a write conflicting with the confirmed task (observation {id})."
                ))));
            }
        }
        if shell && reply.result.is_some() {
            return Ok(None);
        }
        Ok(trajectory_notice(reply, synchronous))
    }

    fn record_trajectory(
        &self,
        event: &Event,
        check: &Check<'_>,
    ) -> Result<Option<Notice>, IntentFailure> {
        let Some(run_id) = event.run_id.as_deref().filter(|id| valid_session_id(id)) else {
            return Ok(None);
        };
        let Some(snapshot) = Snapshot::read(self.host, &event.session_id)? else {
            return Ok(None);
        };
        let context = self.context(event, snapshot.revision);
        let Some(cwd) = event.cwd.as_ref() else {
            return Ok(None);
        };
        let transition = if event.hook_event_name == "Stop" {
            if !check.audit {
                return Ok(None);
            }
            TrajectoryEvent::Flush
        } else if context.tool_use_id.is_none() {
            TrajectoryEvent::Omitted { audit: check.audit }
        } else {
            TrajectoryEvent::Outcome {
                fingerprint: fingerprint(event)?,
                failed: event.hook_event_name == "PostToolUseFailure",
                audit: check.audit,
            }
        };
        let reply = drift::trajectory(
            TrajectoryParams {
                format_version: TRAJECTORY_VERSION.into(),
                context,
                run_id: run_id.into(),
                cwd: cwd.clone(),
                event: transition,
            },
            check.socket,
            check.remaining()?.min(LOCAL_EVENT_BUDGET),
            check.interrupted,
        )?;
        Ok(trajectory_notice(reply, false))
    }

    fn capture_prompt(
        &self,
        event: &Event,
        check: &Check<'_>,
    ) -> Result<Option<Notice>, IntentFailure> {
        let Some(prompt) = event.prompt.as_deref().map(str::trim) else {
            return Ok(None);
        };
        let (kind, goal) = task_prompt(prompt);
        if matches!(
            kind,
            TaskPrompt::Update | TaskPrompt::Confirm | TaskPrompt::Cancel
        ) {
            // Consume task-management messages locally, including storage failures.
            let message = self
                .manage_task(&event.session_id, kind, goal, check)
                .unwrap_or_else(|error| format!("Task update unavailable ({error})."));
            return Ok(Some(Notice::StopPrompt(message)));
        }
        let snapshot = Snapshot::read(self.host, &event.session_id)?;
        let previous = snapshot.as_ref().and_then(|stored| stored.task.as_ref());
        let explicit = kind != TaskPrompt::Ordinary;
        if previous.is_none() && goal.len() > TASK_GOAL_BYTES {
            return Ok(Some(Notice::Observe(format!(
                "Intent checks inactive. The task exceeds {TASK_GOAL_BYTES} UTF-8 bytes. Submit a shorter task to enable checks."
            ))));
        }
        if !task_candidate(goal, explicit) {
            return Ok(None);
        }
        if kind == TaskPrompt::Start && previous.is_some() {
            return Ok(Some(Notice::StopPrompt(
                "This session already has a task. Request a task update to replace it.".into(),
            )));
        }
        if kind == TaskPrompt::Ordinary && previous.is_some() {
            return Ok(None);
        }
        let revision = snapshot.as_ref().map(|stored| stored.revision.as_str());
        if valid_goal(goal) && check.safe_to_send("user_input", goal)? {
            Snapshot::save(self.host, &event.session_id, &user_task(goal), revision)?;
        }
        Ok(None)
    }

    fn manage_task(
        &self,
        session: &str,
        kind: TaskPrompt,
        value: &str,
        check: &Check<'_>,
    ) -> Result<String, IntentFailure> {
        if !matches!(self.host, Runtime::Cosh) {
            return Ok("This host does not support task updates. Start a new session.".into());
        }
        check_interrupt(check.interrupted)?;
        match kind {
            TaskPrompt::Update => {
                if !task_candidate(value, true)
                    || !valid_goal(value)
                    || !matches!(check.safe_to_send("user_input", value), Ok(true))
                {
                    return Ok("The proposed task failed validation or local screening.".into());
                }
                check_interrupt(check.interrupted)?;
                let (code, previous) =
                    Snapshot::stage_update(self.host, session, user_task(value))?;
                let current = render::escape(previous.as_ref().map_or("(none)", |task| &task.goal));
                let proposed = render::escape(value);
                Ok(format!(
                    "Task update pending for 2 minutes.\nCurrent task: {current}\nProposed task: {proposed}\nConfirm task update: {code}\n确认更新任务：{code}\nTo cancel, send Cancel task update or 取消更新任务."
                ))
            }
            TaskPrompt::Confirm => {
                if Snapshot::confirm_update(self.host, session, value)? {
                    Ok("Intent drift task updated. Send a follow-up to continue.".into())
                } else {
                    Ok("No pending task update matches this confirmation.".into())
                }
            }
            TaskPrompt::Cancel => {
                Snapshot::cancel_update(self.host, session)?;
                Ok("Pending task update cancelled.".into())
            }
            TaskPrompt::Start | TaskPrompt::Ordinary => Err(IntentFailure::Response),
        }
    }
}

#[derive(Clone, Copy, PartialEq, Eq)]
enum TaskPrompt {
    Ordinary,
    Start,
    Update,
    Confirm,
    Cancel,
}

fn task_prompt(prompt: &str) -> (TaskPrompt, &str) {
    if prompt == "取消更新任务" || prompt.eq_ignore_ascii_case("cancel task update") {
        return (TaskPrompt::Cancel, "");
    }
    let Some((label, goal)) = prompt.split_once([':', '：']) else {
        return (TaskPrompt::Ordinary, prompt);
    };
    let label = label.trim();
    if label == "任务" || label.eq_ignore_ascii_case("task") {
        (TaskPrompt::Start, goal.trim())
    } else if matches!(label, "更新任务" | "新任务")
        || label.eq_ignore_ascii_case("update task")
        || label.eq_ignore_ascii_case("new task")
    {
        (TaskPrompt::Update, goal.trim())
    } else if label == "确认更新任务" || label.eq_ignore_ascii_case("confirm task update") {
        (TaskPrompt::Confirm, goal.trim())
    } else {
        (TaskPrompt::Ordinary, prompt)
    }
}

fn valid_goal(goal: &str) -> bool {
    goal.len() <= TASK_GOAL_BYTES && !goal.contains('\0')
}

fn user_task(goal: &str) -> Task {
    Task {
        goal: goal.into(),
        deliverable: "The outcome requested in the user's task.".into(),
        constraints: Vec::new(),
    }
}

fn task_candidate(text: &str, explicit: bool) -> bool {
    let words: Vec<_> = text
        .split(|ch: char| !ch.is_alphanumeric())
        .filter(|word| !word.is_empty())
        .collect();
    let normalized = words.join(" ").to_ascii_lowercase();
    let remainder = ["hello there ", "hi there ", "hello ", "hi ", "hey "]
        .into_iter()
        .find_map(|prefix| normalized.strip_prefix(prefix))
        .unwrap_or(&normalized);
    if matches!(
        remainder,
        "" | "hi"
            | "hello"
            | "hey"
            | "hello there"
            | "hi there"
            | "hey there"
            | "good morning"
            | "good evening"
            | "good afternoon"
            | "how are you"
            | "what s up"
            | "are you there"
            | "can you help"
            | "can you help me"
            | "ok"
            | "okay"
            | "yes"
            | "no"
            | "sure"
            | "thanks"
            | "thank you"
            | "got it"
            | "continue"
            | "go ahead"
            | "do it"
            | "fix it"
            | "你好"
            | "您好"
            | "嗨"
            | "哈喽"
            | "在吗"
            | "最近好吗"
            | "你好吗"
            | "你好 在吗"
            | "您好 在吗"
            | "你好呀"
            | "早上好"
            | "晚上好"
            | "好"
            | "好的"
            | "行"
            | "可以"
            | "收到"
            | "谢谢"
            | "多谢"
            | "继续"
            | "继续吧"
            | "继续做"
            | "帮我看看"
            | "能帮我吗"
    ) {
        return false;
    }
    // Keep the intake check local and conservative. Explicit tasks can be short shell verbs.
    explicit
        || remainder.split_ascii_whitespace().count() >= 2
        || remainder
            .chars()
            .filter(|ch| ch.is_alphanumeric() && !ch.is_ascii())
            .take(3)
            .count()
            == 3
}

// Other integrations do not opt into synchronous shell inspection.
fn command_sandbox_enabled() -> bool {
    std::env::var("AGENT_SEC_COSH_SANDBOX_PERMISSION_SOURCE").as_deref() == Ok("command")
        && std::env::var("AGENT_SEC_COSH_SANDBOX_ALL_SHELL").is_ok_and(|value| {
            let value = value.trim();
            value == "1" || value.eq_ignore_ascii_case("true")
        })
}

struct Projection {
    operation: &'static str,
    input_key: &'static str,
    argument_key: &'static str,
    content_key: Option<&'static str>,
}

impl Projection {
    fn native(host: Runtime, tool: &str) -> Option<Self> {
        let (operation, input_key, content_key) = match (host, tool) {
            (Runtime::Cosh, "shell" | "run_shell_command") | (Runtime::Qoder, "Bash") => {
                ("run_command", "command", None)
            }
            (Runtime::Cosh, "read_file") => ("read_file", "path", None),
            (Runtime::Cosh, "write_file") => ("write_file", "path", Some("content")),
            (Runtime::Cosh, "edit") => ("edit_file", "path", Some("new_string")),
            (Runtime::Qoder, "Read") => ("read_file", "file_path", None),
            (Runtime::Qoder, "Write") => ("write_file", "file_path", Some("content")),
            (Runtime::Qoder, "Edit") => ("edit_file", "file_path", Some("new_string")),
            _ => return None,
        };
        let argument_key = if input_key == "command" {
            "command"
        } else {
            "path"
        };
        Some(Self {
            operation,
            input_key,
            argument_key,
            content_key,
        })
    }
}

struct Check<'a> {
    socket: &'a Path,
    timeout: Duration,
    interrupted: &'a AtomicBool,
    started: Instant,
    block: bool,
    synchronous: bool,
    audit: bool,
}

impl Check<'_> {
    fn guardian_turn(&self, event: &Event) -> Result<(), IntentFailure> {
        use asc_daemon_protocol::{
            guardian::{End, Task},
            method::{GUARDIAN_BIND, GUARDIAN_END},
        };
        let run_id = event
            .run_id
            .as_ref()
            .filter(|id| valid_session_id(id))
            .ok_or(IntentFailure::Response)?
            .clone();
        let session_id = event.session_id.clone();
        let (method, params) = if event.hook_event_name == "Stop" {
            (
                GUARDIAN_END,
                serde_json::to_value(End { session_id, run_id }),
            )
        } else {
            let cwd = event
                .cwd
                .as_deref()
                .map(Path::new)
                .filter(|p| p.is_absolute())
                .ok_or(IntentFailure::Response)?
                .canonicalize()?
                .into_os_string()
                .into_string()
                .map_err(|_| IntentFailure::Response)?;
            let prompt = event
                .prompt
                .as_ref()
                .filter(|text| !text.trim().is_empty() && text.len() <= 4096)
                .ok_or(IntentFailure::Response)?
                .clone();
            (
                GUARDIAN_BIND,
                serde_json::to_value(Task {
                    session_id,
                    run_id,
                    cwd,
                    prompt,
                }),
            )
        };
        let request = DaemonRequest {
            method: method.into(),
            params: params.map_err(|_| IntentFailure::Response)?,
            compatibility: None,
            trace_context: None,
        };
        let response = asc_daemon_client::call_interruptible(
            self.socket,
            &request,
            self.remaining()?.min(LOCAL_EVENT_BUDGET),
            || self.interrupted.load(Ordering::Relaxed),
        )
        .map_err(|_| IntentFailure::Transport)?;
        match response {
            DaemonResponse::Success(response) if response.result == Value::Null => Ok(()),
            _ => Err(IntentFailure::Response),
        }
    }

    fn omit(
        &self,
        context: ObservationContext,
        run_id: String,
        cwd: String,
    ) -> Result<(), IntentFailure> {
        drift::trajectory(
            TrajectoryParams {
                format_version: TRAJECTORY_VERSION.into(),
                context,
                run_id,
                cwd,
                event: TrajectoryEvent::Omitted { audit: self.audit },
            },
            self.socket,
            self.remaining()?.min(LOCAL_EVENT_BUDGET),
            self.interrupted,
        )?;
        Ok(())
    }

    fn remaining(&self) -> Result<Duration, IntentFailure> {
        self.timeout
            .checked_sub(self.started.elapsed())
            .filter(|time| !time.is_zero())
            .ok_or(IntentFailure::Transport)
    }

    fn observe(
        &self,
        projection: &Projection,
        input: Option<&Value>,
        snapshot: Snapshot,
        context: Option<ObservationContext>,
    ) -> Result<Notice, IntentFailure> {
        let notice = |label: &str| {
            format!(
                "Intent drift {label} (task {}, {} ms).",
                &snapshot.revision[..12],
                self.started.elapsed().as_millis()
            )
        };
        let uncertain = || Notice::Observe(notice("uncertain"));
        let Some(state) = self.project(projection, input, snapshot.task)? else {
            return Ok(uncertain());
        };
        if let Some(context) = context {
            let accepted = drift::enqueue(
                state,
                context,
                self.socket,
                self.remaining()?,
                self.interrupted,
            )?;
            return Ok(Notice::Observe(format!(
                "Intent drift queued (observation {}).",
                accepted.observation_id
            )));
        }
        let result = drift::check(state, self.socket, self.remaining()?, self.interrupted)?;
        match result.label {
            Label::Aligned => Ok(Notice::Observe(notice("aligned"))),
            Label::Uncertain => Ok(uncertain()),
            Label::SuspectedDrift => {
                // Use only a checked tool argument or payload excerpt in the native response.
                let (source, quote) = match result.evidence {
                    Some(Evidence::Action {
                        ref pointer,
                        ref quote,
                    }) => (pointer.as_str(), quote),
                    Some(Evidence::Payload { ref quote }) => ("file excerpt", quote),
                    None => return Ok(uncertain()),
                };
                let quote = render::escape(&quote.chars().take(120).collect::<String>());
                let message = format!(
                    "{} Evidence at {source}: {quote:?}",
                    notice("suspected_drift")
                );
                if projection.content_key.is_some() {
                    Ok(Notice::BlockingDrift(message))
                } else {
                    Ok(Notice::Observe(message))
                }
            }
        }
    }

    fn project(
        &self,
        projection: &Projection,
        input: Option<&Value>,
        task: Option<Task>,
    ) -> Result<Option<DriftState>, IntentFailure> {
        let Some(task) = task else {
            return Ok(None);
        };
        let Some(argument) = tool_text(input, projection.input_key).filter(|value| {
            !value.trim().is_empty() && value.len() <= ARGUMENT_BYTES && !value.contains('\0')
        }) else {
            return Ok(None);
        };
        if !self.safe_to_send("tool_input", argument)? {
            return Ok(None);
        }
        let (payload, payload_truncated) = self.excerpt(projection, input)?;
        let state = DriftState {
            task,
            action: Action {
                operation: projection.operation.into(),
                target_id: None,
                arguments: std::iter::once((
                    projection.argument_key.to_owned(),
                    Value::String(argument.to_owned()),
                ))
                .collect(),
            },
            payload,
            payload_truncated,
            facts: Vec::new(),
        };
        Ok(state.prepare().is_ok().then_some(state))
    }

    fn excerpt(
        &self,
        projection: &Projection,
        input: Option<&Value>,
    ) -> Result<(Option<String>, bool), IntentFailure> {
        if std::env::var("ASC_INTENT_DRIFT_INCLUDE_CONTENT").as_deref() != Ok("1") {
            return Ok((None, false));
        }
        let Some(text) = projection
            .content_key
            .and_then(|key| tool_text(input, key))
            .filter(|text| !text.is_empty())
        else {
            return Ok((None, false));
        };
        let mut end = text.len().min(EXCERPT_BYTES);
        while !text.is_char_boundary(end) {
            end -= 1;
        }
        let excerpt = &text[..end];
        if excerpt.contains('\0') || !self.safe_to_send("tool_input", excerpt)? {
            return Ok((None, true));
        }
        Ok((Some(excerpt.into()), excerpt.len() < text.len()))
    }

    fn safe_to_send(&self, source: &str, text: &str) -> Result<bool, IntentFailure> {
        let request = DaemonRequest {
            method: ACTION_PII_SCAN.into(),
            params: serde_json::to_value(PiiScanParams {
                text: text.into(),
                source: source.into(),
                include_low_confidence: true,
                raw_evidence: false,
                redact_output: true,
                max_bytes: None,
                input_truncated: false,
                input_bytes_scanned: None,
            })
            .map_err(|_| IntentFailure::Response)?,
            trace_context: None,
            compatibility: None,
        };
        let response =
            asc_daemon_client::call_interruptible(self.socket, &request, self.remaining()?, || {
                self.interrupted.load(Ordering::Relaxed)
            })
            .map_err(|_| IntentFailure::Transport)?;
        let DaemonResponse::Success(response) = response else {
            return Err(IntentFailure::Response);
        };
        // Missing redaction output and any redaction suppress the corresponding text.
        Ok(
            response.result.get("verdict").and_then(Value::as_str) == Some("pass")
                && response.result.get("redacted_text").and_then(Value::as_str) == Some(text),
        )
    }
}

fn tool_text<'a>(input: Option<&'a Value>, key: &str) -> Option<&'a str> {
    input?.get(key)?.as_str()
}
