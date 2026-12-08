use super::{CommitPlan, InlineState, Stage};
use std::time::{Duration, Instant};

#[derive(Clone, Debug, Default)]
pub(crate) enum PendingCommit {
    #[default]
    Clear,
    Unknown(Option<CommitPlan>),
}

impl PendingCommit {
    pub(crate) fn is_pending(&self) -> bool {
        matches!(self, Self::Unknown(_))
    }
}

pub(crate) fn commit_result_message(
    committed: bool,
    first_question: bool,
    zh: bool,
) -> &'static str {
    match (committed, first_question, zh) {
        (true, true, true) => "登录已保存，原问题未发送。",
        (true, true, false) => "Sign-in was saved. The question was not sent.",
        (true, false, true) => "登录已保存。",
        (true, false, false) => "Sign-in was saved.",
        (false, true, true) => "保存结果未确认，原问题未发送。用 /auth 核对。",
        (false, true, false) => {
            "Sign-in save result is unknown. The question was not sent. Check /auth."
        }
        (false, false, true) => "保存结果未确认。用 /auth 核对。",
        (false, false, false) => "Sign-in save result is unknown. Check /auth.",
    }
}

pub(crate) fn shutdown(state: &mut InlineState) -> bool {
    let Some(mut task) = state.auth.oauth_task.take() else {
        return false;
    };
    let saving = task.stage == Stage::Saving;
    task.child.stdin.take();
    let deadline = Instant::now() + Duration::from_secs(2);
    while matches!(task.child.try_wait(), Ok(None)) && Instant::now() < deadline {
        let _ = task.receive();
        std::thread::sleep(Duration::from_millis(10));
    }
    for _ in 0..4 {
        let _ = task.receive();
        if task.output_closed {
            break;
        }
    }
    let terminal_complete = task.terminal_received
        && task.output_closed
        && !task.protocol_invalid
        && task.buffer.is_empty()
        && matches!(task.child.try_wait(), Ok(Some(status)) if status.success());
    let committed = terminal_complete && task.finished.is_some();
    if committed && state.auth.host.is_guide() {
        use crate::runtime::guide::result::{ActionKind, ChangeFact, Verification};
        state.auth.record_fact(
            ActionKind::Configure,
            ChangeFact::Committed,
            Verification::Verified,
        );
    }
    let safely_not_started =
        terminal_complete && task.commit_not_started && task.commit_plan.is_none();
    if (saving || task.stage == Stage::Saving) && !committed && !safely_not_started {
        state.auth.outcome.oauth_pending_commit = PendingCommit::Unknown(task.commit_plan.clone());
    }
    committed
}

pub(in crate::auth) fn show_cancel_result<W: std::io::Write>(
    state: &InlineState,
    output: &mut W,
    committed: bool,
) -> std::io::Result<()> {
    if !committed && !state.auth.outcome.oauth_pending_commit.is_pending() {
        return Ok(());
    }
    let first_question = state
        .auth
        .state
        .as_ref()
        .is_some_and(|auth| auth.backend == super::AuthBackend::ActiveRun);
    let message = commit_result_message(
        committed,
        first_question,
        state.language == super::Language::ZhCn,
    );
    super::RatatuiInlineRenderer::for_terminal()
        .with_language(state.language)
        .write_notice_panel(
            output,
            super::NoticePanelModel {
                title: "OAuth",
                body: vec![message.into()],
                footer: None,
            },
        )
}

pub(in crate::auth) fn resolve_pending_commit(
    core: &crate::adapter::CoshCoreAdapter,
    state: &mut InlineState,
) {
    let PendingCommit::Unknown(Some(plan)) = &state.auth.outcome.oauth_pending_commit else {
        return;
    };
    let Ok(reference) = serde_json::to_value(plan) else {
        return;
    };
    let Ok(result) = core.registry_query("auth", "oauth_commit_state", reference) else {
        return;
    };
    if matches!(
        result.get("outcome").and_then(serde_json::Value::as_str),
        Some("not_committed" | "committed" | "superseded")
    ) {
        state.auth.outcome.oauth_pending_commit = PendingCommit::Clear;
    }
}
