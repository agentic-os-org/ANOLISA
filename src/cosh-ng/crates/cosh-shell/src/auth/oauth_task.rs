use std::io::{self, Read, Write};
use std::os::fd::AsRawFd;
use std::os::unix::process::CommandExt;
use std::process::{Child, Stdio};
use std::time::{Duration, Instant};

use nix::fcntl::{fcntl, FcntlArg, OFlag};
use serde::{Deserialize, Serialize};
#[cfg(test)]
use serde_json::json;
use uuid::Uuid;

use crate::adapter::AdapterInstance;
use crate::runtime::prelude::{
    AuthResponse, Language, NoticePanelModel, QuestionInputFeedback, QuestionPanelModel,
    QuestionPanelPresentation, QuestionSelectionMode, RatatuiInlineRenderer, RawInputCapture,
};
use crate::runtime::state::InlineState;
use crate::types::ShellEvent;

use super::prompt::{clear_active_auth_panel, render_current_auth_panel};
use super::runtime::AuthBackend;

mod failure_copy;
mod panel;
mod recovery;
use failure_copy::{failure_category, failure_message, safe_failure_code};
pub(super) use panel::render;
pub(crate) use recovery::{commit_result_message, shutdown, PendingCommit};
pub(super) use recovery::{resolve_pending_commit, show_cancel_result};

#[derive(Deserialize)]
#[serde(tag = "phase", rename_all = "snake_case", deny_unknown_fields)]
enum Frame {
    Waiting,
    Saving {
        #[serde(default)]
        plan: Option<CommitPlan>,
    },
    Done {
        generation: u64,
        domain: String,
    },
    Failed {
        code: String,
        #[serde(default)]
        commit_not_started: bool,
    },
}

#[derive(Clone, Debug, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct CommitPlan {
    writer_pid: u32,
    generation: u64,
    slot: String,
    starting_sha256: String,
    candidate_sha256: String,
}

impl CommitPlan {
    fn valid(&self) -> bool {
        self.writer_pid > 0
            && self.writer_pid <= i32::MAX as u32
            && self.generation > 0
            && self
                .slot
                .strip_prefix("candidate-")
                .and_then(|slot| Uuid::parse_str(slot).ok())
                .is_some_and(|slot| !slot.is_nil())
            && [&self.starting_sha256, &self.candidate_sha256]
                .iter()
                .all(|digest| {
                    digest.len() == 64 && digest.bytes().all(|byte| byte.is_ascii_hexdigit())
                })
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum Stage {
    Preparing,
    Waiting,
    Saving,
}

pub(super) struct Task {
    child: Child,
    origin: String,
    run_id: Option<String>,
    id: String,
    buffer: Vec<u8>,
    deadline: Instant,
    stage: Stage,
    finished: Option<(u64, String)>,
    commit_plan: Option<CommitPlan>,
    commit_not_started: bool,
    terminal_received: bool,
    protocol_invalid: bool,
    output_closed: bool,
}

impl std::fmt::Debug for Task {
    fn fmt(&self, formatter: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        formatter
            .debug_struct("OAuthTask")
            .field("stage", &self.stage)
            .finish_non_exhaustive()
    }
}

impl Drop for Task {
    fn drop(&mut self) {
        self.child.stdin.take();
        let deadline = Instant::now() + Duration::from_secs(2);
        while matches!(self.child.try_wait(), Ok(None)) && Instant::now() < deadline {
            std::thread::sleep(Duration::from_millis(10));
        }
        crate::adapter::terminate_and_reap_process(&mut self.child);
    }
}

impl Task {
    pub(super) fn capture(&self) -> RawInputCapture {
        RawInputCapture::Question {
            id: self.id.clone(),
            option_count: 0,
            selected: 0,
            allow_free_text: false,
            multiple: false,
            secret: false,
        }
    }

    fn stage(&mut self, stage: Stage) {
        self.stage = stage;
        self.id = format!("oauth-task-{}", Uuid::new_v4());
    }

    fn frame(&mut self, frame: Frame) -> Result<bool, &'static str> {
        if self.terminal_received {
            return Err("protocol");
        }
        match frame {
            Frame::Waiting if self.stage == Stage::Preparing => self.stage(Stage::Waiting),
            Frame::Saving { plan } if matches!(self.stage, Stage::Waiting | Stage::Saving) => {
                if let Some(plan) = plan {
                    if self.commit_plan.is_some()
                        || !plan.valid()
                        || plan.writer_pid != self.child.id()
                    {
                        return Err("protocol");
                    }
                    self.commit_plan = Some(plan);
                }
                if self.stage == Stage::Saving {
                    return Ok(false);
                }
                self.stage(Stage::Saving);
            }
            Frame::Done { generation, domain }
                if self.stage == Stage::Saving
                    && generation > 0
                    && domain.len() == 64
                    && domain.bytes().all(|byte| byte.is_ascii_hexdigit()) =>
            {
                self.finished = Some((generation, domain));
                self.terminal_received = true;
                return Ok(false);
            }
            Frame::Failed {
                code,
                commit_not_started,
            } => {
                self.commit_not_started = commit_not_started && self.commit_plan.is_none();
                self.terminal_received = true;
                return Err(safe_failure_code(&code));
            }
            _ => return Err("protocol"),
        }
        Ok(true)
    }

    fn receive(&mut self) -> Result<bool, &'static str> {
        let result = self.receive_frames();
        if result == Err("protocol") {
            self.protocol_invalid = true;
        }
        result
    }

    fn receive_frames(&mut self) -> Result<bool, &'static str> {
        let mut redraw = false;
        let mut bytes = [0; 4096];
        for _ in 0..4 {
            while let Some(end) = self.buffer.iter().position(|byte| *byte == b'\n') {
                if end > 1024 {
                    return Err("protocol");
                }
                let frame = serde_json::from_slice(&self.buffer[..end]).map_err(|_| "protocol")?;
                self.buffer.drain(..=end);
                redraw |= self.frame(frame)?;
            }
            if self.buffer.len() > 1024 {
                return Err("protocol");
            }
            let stdout = self.child.stdout.as_mut().ok_or("protocol")?;
            match stdout.read(&mut bytes) {
                Ok(0) => {
                    self.output_closed = true;
                    if !self.buffer.is_empty() {
                        return Err("protocol");
                    }
                    break;
                }
                Ok(count) => self.buffer.extend_from_slice(&bytes[..count]),
                Err(error) if error.kind() == io::ErrorKind::WouldBlock => break,
                Err(error) if error.kind() == io::ErrorKind::Interrupted => continue,
                Err(_) => return Err("protocol"),
            }
            while let Some(end) = self.buffer.iter().position(|byte| *byte == b'\n') {
                if end > 1024 {
                    return Err("protocol");
                }
                let frame = serde_json::from_slice(&self.buffer[..end]).map_err(|_| "protocol")?;
                self.buffer.drain(..=end);
                redraw |= self.frame(frame)?;
            }
            if self.buffer.len() > 1024 {
                return Err("protocol");
            }
        }
        Ok(redraw)
    }
}

pub(super) fn advertised(state: &InlineState) -> bool {
    state
        .auth
        .state
        .as_ref()
        .is_some_and(|auth| advertised_for(state, auth.backend))
}

pub(super) fn advertised_for(state: &InlineState, backend: AuthBackend) -> bool {
    if state.auth.outcome.oauth_pending_commit.is_pending() {
        return false;
    }
    match backend {
        AuthBackend::ActiveRun => state
            .agent_run
            .active
            .as_ref()
            .is_some_and(|run| run.handle.control_capabilities().oauth_login_task_v1),
        AuthBackend::CoreRegistry => state.auth.oauth_login_task_v1,
    }
}

pub(super) fn start(adapter: &AdapterInstance, state: &mut InlineState) -> io::Result<()> {
    let AdapterInstance::CoshCore(core) = adapter else {
        return Err(io::ErrorKind::Unsupported.into());
    };
    if !core.allow_model_call || !advertised(state) || state.auth.oauth_task.is_some() {
        return Err(io::ErrorKind::PermissionDenied.into());
    }
    let auth = state
        .auth
        .state
        .as_ref()
        .ok_or(io::ErrorKind::InvalidInput)?;
    let mut command = crate::adapter::command_with_trusted_startup_path(&core.program);
    if let Some(workspace) = core.shell_cwd.lock().ok().and_then(|cwd| cwd.clone()) {
        command.arg("--workspace").arg(workspace);
    }
    let child = command
        .args(["--oauth-login-task", "browser"])
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::null())
        .process_group(0)
        .spawn()?;
    let task = Task {
        child,
        origin: auth.id.clone(),
        run_id: if auth.backend == AuthBackend::ActiveRun {
            state
                .agent_run
                .active
                .as_ref()
                .map(|run| run.request.id.clone())
        } else {
            None
        },
        id: format!("oauth-task-{}", Uuid::new_v4()),
        buffer: Vec::new(),
        deadline: Instant::now() + Duration::from_secs(365),
        stage: Stage::Preparing,
        finished: None,
        commit_plan: None,
        commit_not_started: false,
        terminal_received: false,
        protocol_invalid: false,
        output_closed: false,
    };
    for fd in [
        task.child
            .stdout
            .as_ref()
            .ok_or(io::ErrorKind::BrokenPipe)?
            .as_raw_fd(),
        task.child
            .stdin
            .as_ref()
            .ok_or(io::ErrorKind::BrokenPipe)?
            .as_raw_fd(),
    ] {
        let flags = OFlag::from_bits_truncate(fcntl(fd, FcntlArg::F_GETFL)?);
        fcntl(fd, FcntlArg::F_SETFL(flags | OFlag::O_NONBLOCK))?;
    }
    state.auth.oauth_task = Some(task);
    Ok(())
}

fn redraw<W: Write>(state: &mut InlineState, output: &mut W) -> io::Result<()> {
    clear_active_auth_panel(state, output)?;
    render_current_auth_panel(state, output)
}

fn failure<W: Write>(state: &mut InlineState, output: &mut W, code: &str) -> io::Result<()> {
    let first_question = state
        .auth
        .state
        .as_ref()
        .is_some_and(|auth| auth.backend == AuthBackend::ActiveRun);
    let committed = shutdown(state);
    let saving = state.auth.outcome.oauth_pending_commit.is_pending();
    let zh = state.language == Language::ZhCn;
    let message = if committed || saving {
        commit_result_message(committed, first_question, zh)
    } else {
        failure_message(
            if code == "timeout" {
                "timeout"
            } else {
                failure_category(code)
            },
            zh,
        )
    };
    let mut message = message.to_string();
    if safe_failure_code(code) != "failed" && !saving {
        message.push_str(&format!("\nCode: {code}"));
    }
    if matches!(failure_category(code), "not_activated" | "permission") && !saving {
        message.push('\n');
        message.push_str(&crate::ui::trial_layout::activation_wait_guidance(
            state.language,
        ));
    }
    if let Some(auth) = state.auth.state.as_mut() {
        auth.error_message = Some(message.clone());
        auth.field_capture_revision = auth.field_capture_revision.saturating_add(1);
    }
    if saving {
        state.auth.oauth_login_task_v1 = false;
    }
    redraw(state, output)
}

pub(crate) fn poll<W: Write>(state: &mut InlineState, output: &mut W) -> io::Result<()> {
    let Some(task) = state.auth.oauth_task.as_mut() else {
        return Ok(());
    };
    if !state.auth.state.as_ref().is_some_and(|auth| {
        auth.id == task.origin
            && task.run_id.as_ref().is_none_or(|owner| {
                state
                    .agent_run
                    .active
                    .as_ref()
                    .is_some_and(|run| &run.request.id == owner)
            })
    }) {
        shutdown(state);
        return clear_active_auth_panel(state, output);
    }
    if Instant::now() >= task.deadline {
        return failure(state, output, "timeout");
    }
    let changed = match task.receive() {
        Ok(changed) => changed,
        Err(error) => return failure(state, output, error),
    };
    match task.child.try_wait() {
        Ok(None) if changed => redraw(state, output),
        Ok(None) => Ok(()),
        Ok(Some(status)) if status.success() => {
            if let Err(error) = task.receive() {
                return failure(state, output, error);
            }
            if !task.buffer.is_empty() {
                return failure(state, output, "protocol");
            }
            if let Some((generation, domain)) = task.finished.take() {
                complete(state, output, generation, domain)
            } else {
                failure(state, output, "protocol")
            }
        }
        _ => failure(state, output, "protocol"),
    }
}

fn complete<W: Write>(
    state: &mut InlineState,
    output: &mut W,
    generation: u64,
    domain: String,
) -> io::Result<()> {
    let owner = state
        .auth
        .oauth_task
        .take()
        .and_then(|task| task.run_id.clone());
    clear_active_auth_panel(state, output)?;
    let Some(auth) = state.auth.state.take() else {
        return Ok(());
    };
    if auth.backend == AuthBackend::ActiveRun {
        let result = state
            .agent_run
            .active
            .as_ref()
            .filter(|run| owner.as_deref() == Some(run.request.id.as_str()))
            .ok_or_else(|| "original question is no longer active".to_owned())
            .and_then(|run| {
                run.handle.respond_auth(AuthResponse {
                    request_id: auth.request_id,
                    provider_id: "aliyun_oauth".into(),
                    provider_type: None,
                    values: [
                        ("oauth_generation".into(), generation.to_string()),
                        ("oauth_domain".into(), domain),
                    ]
                    .into(),
                    persist: false,
                })
            });
        return super::active_submission::finish_active_submission(
            result,
            &auth.id,
            &mut state.auth.completed_ids,
            state.language,
            output,
        );
    }
    if state.auth.host.is_guide() {
        state.auth.menu_reload = true;
        use crate::runtime::guide::result::{ActionKind, ChangeFact, Verification};
        state.auth.record_fact(
            ActionKind::Configure,
            ChangeFact::Committed,
            Verification::Verified,
        );
    } else {
        RatatuiInlineRenderer::for_terminal().write_notice_panel(
            output,
            NoticePanelModel {
                title: "OAuth",
                body: vec![if state.language == Language::ZhCn {
                    "阿里云账号登录已保存。"
                } else {
                    "Alibaba Cloud sign-in saved."
                }
                .into()],
                footer: None,
            },
        )?;
        crate::slash::prompt::write_shell_prompt(state, output)?;
    }
    Ok(())
}

pub(super) fn handle_card<W: Write>(
    state: &mut InlineState,
    event: &ShellEvent,
    output: &mut W,
) -> io::Result<bool> {
    let Some(task) = state.auth.oauth_task.as_mut() else {
        return Ok(false);
    };
    let value = event.input.as_deref().unwrap_or("");
    match event.message.as_deref() {
        Some("question_cancel" | "question_abort" | "cancel") if value == task.id => {
            super::runtime::cancel_auth_panel(state, output)?;
        }
        _ => {}
    }
    Ok(true)
}

#[cfg(test)]
#[path = "../../tests/raw_cli/oauth_task_terminal.rs"]
mod terminal_tests;
