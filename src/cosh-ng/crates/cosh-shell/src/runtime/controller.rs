use std::io::Write;
use std::time::Duration;

use crate::question::runtime::pending_question_capture;
use crate::runtime::approval_state::ApprovalRequestStatus;
use crate::runtime::prelude::*;
use crate::runtime::question_terminal::redraw_active_question_if_width_changed;
use crate::runtime::state::InlineState;
use crate::shell_host::ShellEventView;

use super::dispatcher::RuntimeDispatcher;
use super::events::ShellEventSnapshot;
use super::terminal::CrLfWriter;

mod bootstrap;
mod failopen;
mod input_wait;
mod startup_auth;

use input_wait::input_wait_timeout_recovery_action;

pub(crate) use bootstrap::{
    run_adapter_demo, run_demo, run_host_demo, run_interactive, run_interactive_demo, run_raw,
};

fn render_raw_inline_event_view<W: Write>(
    view: ShellEventView<'_>,
    output: &mut W,
    adapter: &AdapterInstance,
    shell_label: &str,
    inline_state: &mut InlineState,
) -> std::io::Result<RawObserverAction> {
    if inline_state.startup_session.compact && !inline_state.rendered_startup_banner {
        if let Some(prompt) = view.prompt_snapshot() {
            inline_state.startup_session.prompt_snapshot = Some(prompt.clone());
        }
    }
    inline_state
        .startup_session
        .login_invitation
        .observe_prompt(view.prompt_snapshot());
    let snapshot = ShellEventSnapshot::with_base(view.base(), view.events());
    if let Some(audit) = inline_state.audit.as_mut() {
        let batch = snapshot.batch_since(inline_state.control.event_cursor());
        audit.observe_shell_event_batch(batch.events);
    }
    let mut terminal_output = CrLfWriter::new(output);
    crate::approval::panel::redraw_approval_if_size_changed(inline_state, &mut terminal_output)?;
    if inline_state.questions.active_panel_id.is_some() {
        redraw_active_question_if_width_changed(
            inline_state,
            &mut terminal_output,
            RatatuiInlineRenderer::for_terminal().with_language(inline_state.language),
        )?;
    }
    let actions = RuntimeDispatcher::dispatch_inline_batch(
        &snapshot,
        adapter,
        shell_label,
        inline_state,
        &mut terminal_output,
    )?;
    RuntimeDispatcher::apply_actions(actions, inline_state);
    if let Some(id) = inline_state
        .approvals
        .pending_capture_invalidations
        .pop_front()
    {
        return Ok(RawObserverAction::InvalidateApprovalCapture(id));
    }
    if let Some(id) = inline_state.auth.ecs_trial.take_invalidation() {
        return Ok(RawObserverAction::InvalidateTrialCapture(id));
    }
    if let Some(request) = inline_state
        .control
        .shell_handoff_mut()
        .emit_next_approved(snapshot.cursor().position())
    {
        if inline_state.trigger_pty_prompt {
            inline_state.trigger_pty_prompt = false;
            inline_state.pending_input_ghost = None;
            inline_state.pending_input_ghost_route = Default::default();
            inline_state.pending_input_ghost_binding = None;
            return Ok(RawObserverAction::EmitToPtyWithPromptRestore(request));
        }
        return Ok(RawObserverAction::EmitToPty(request));
    }
    sync_pending_question_panel(inline_state, &mut terminal_output)?;
    if let Some(capture) = pending_card_capture(inline_state) {
        return Ok(RawObserverAction::CaptureInput(capture));
    }
    if inline_state.auth.ecs_trial.preference_job.is_some() {
        return Ok(RawObserverAction::HoldShellOutput);
    }
    if inline_state.trigger_pty_prompt {
        inline_state.trigger_pty_prompt = false;
        let ghost_route = std::mem::take(&mut inline_state.pending_input_ghost_route);
        let suggestion_surface = match &ghost_route {
            crate::raw_input::PromptGhostRoute::AgentSelection { candidates, .. } => {
                let items = candidates
                    .iter()
                    .map(|candidate| crate::ui::guidance::SuggestionItem {
                        id: candidate.suggestion_id.clone(),
                        question: candidate.text.clone(),
                    })
                    .collect::<Vec<_>>();
                let (width, height) = ratatui::crossterm::terminal::size().unwrap_or((80, 0));
                Some(crate::ui::guidance::suggestion_surface_payload(
                    &items, width, height,
                ))
            }
            _ => None,
        };
        return Ok(RawObserverAction::RestorePrompt {
            ghost_text: inline_state.pending_input_ghost.take(),
            ghost_route,
            suggestion_surface,
        });
    }
    let shell_busy = inline_state.control.shell_busy();
    if let Some(action) =
        shell_handoff_timeout_recovery_action(inline_state, shell_busy, &mut terminal_output)?
    {
        return Ok(action);
    }
    if let Some(action) =
        input_wait_timeout_recovery_action(inline_state, shell_busy, &mut terminal_output)?
    {
        return Ok(action);
    }
    let shell_handoff_pending = inline_state
        .control
        .shell_handoff()
        .pending_front()
        .is_some();
    if shell_busy || shell_handoff_pending {
        Ok(RawObserverAction::RawPassthrough)
    } else if inline_state
        .agent_run
        .active
        .as_ref()
        .is_some_and(|run| !run.completed)
    {
        Ok(RawObserverAction::DelayShellOutput)
    } else {
        Ok(RawObserverAction::Continue)
    }
}

#[cfg(test)]
fn render_raw_inline_events<W: Write>(
    events: &[ShellEvent],
    output: &mut W,
    adapter: &AdapterInstance,
    shell_label: &str,
    inline_state: &mut InlineState,
) -> std::io::Result<RawObserverAction> {
    render_raw_inline_event_view(
        ShellEventView::new(0, events),
        output,
        adapter,
        shell_label,
        inline_state,
    )
}

fn shell_handoff_timeout_recovery_action<W: Write>(
    state: &mut InlineState,
    shell_busy: bool,
    output: &mut W,
) -> std::io::Result<Option<RawObserverAction>> {
    shell_handoff_timeout_recovery_action_with_timeout(
        state,
        shell_busy,
        output,
        configured_shell_handoff_timeout(),
    )
}

fn shell_handoff_timeout_recovery_action_with_timeout<W: Write>(
    state: &mut InlineState,
    shell_busy: bool,
    output: &mut W,
    timeout: Option<Duration>,
) -> std::io::Result<Option<RawObserverAction>> {
    let shell_handoff_pending = state.control.shell_handoff().pending_front().is_some();
    if !shell_busy && !shell_handoff_pending {
        if let Some(timeout) = state.pending_shell_handoff_timeout_notice.take() {
            render_shell_handoff_timeout_notice(state, output, timeout)?;
            return Ok(Some(RawObserverAction::RestorePrompt {
                ghost_text: None,
                ghost_route: Default::default(),
                suggestion_surface: None,
            }));
        }
        return Ok(None);
    }

    let Some(timeout) = timeout else {
        return Ok(None);
    };
    let marked_timeout = state
        .control
        .shell_handoff_mut()
        .mark_timeout_interrupt_if_elapsed(timeout);
    if !marked_timeout {
        return Ok(None);
    }
    state.pending_shell_handoff_timeout_notice = Some(timeout);
    Ok(Some(RawObserverAction::InterruptForeground))
}

fn render_shell_handoff_timeout_notice<W: Write>(
    state: &InlineState,
    output: &mut W,
    timeout: Duration,
) -> std::io::Result<()> {
    let i18n = state.i18n();
    let timeout_secs = timeout.as_secs().to_string();
    RatatuiInlineRenderer::for_terminal()
        .with_language(state.language)
        .write_notice_panel(
            output,
            NoticePanelModel {
                title: i18n.t(MessageId::ApprovalShellHandoffTimeoutTitle),
                body: vec![
                    i18n.format(
                        MessageId::ApprovalShellHandoffTimeoutExceededBody,
                        &[("seconds", &timeout_secs)],
                    ),
                    i18n.t(MessageId::ApprovalShellHandoffTimeoutInterruptBody)
                        .to_string(),
                ],
                footer: None,
            },
        )?;
    Ok(())
}

fn configured_shell_handoff_timeout() -> Option<Duration> {
    let secs = std::env::var("COSH_SHELL_HANDOFF_TIMEOUT_SECS")
        .ok()?
        .trim()
        .parse::<u64>()
        .ok()?;
    (secs > 0).then(|| Duration::from_secs(secs))
}

#[cfg(test)]
pub(crate) fn render_inline_guidance<W: Write>(
    events: &[ShellEvent],
    adapter: &AdapterInstance,
    shell_label: &str,
    state: &mut InlineState,
    output: &mut W,
) -> std::io::Result<()> {
    let snapshot = ShellEventSnapshot::new(events);
    let previous_cursor = state.control.event_cursor();
    state.control.set_event_cursor(Default::default());
    let actions =
        RuntimeDispatcher::dispatch_inline_batch(&snapshot, adapter, shell_label, state, output)?;
    RuntimeDispatcher::apply_actions(actions, state);
    state.control.set_event_cursor(previous_cursor);
    Ok(())
}

pub(crate) fn pending_card_capture(state: &InlineState) -> Option<RawInputCapture> {
    if let Some(capture) = crate::auth::trial::pending_capture(state) {
        return Some(capture);
    }
    // #1721 D13: an open draft card owns every keystroke until submit/cancel.
    if let Some(draft) = state.prompt_draft.as_ref() {
        return Some(draft.capture());
    }
    if let Some(capture) = crate::slash::pending_task_form_capture(state) {
        return Some(capture);
    }
    if let Some(capture) = crate::slash::pending_task_snapshot_capture(state) {
        return Some(capture);
    }
    if let Some(session_panel) = state.control.session().pending_panel() {
        return Some(RawInputCapture::Session {
            id: session_panel.id.clone(),
            option_count: session_panel.sessions.len(),
            selected: session_panel.selected_option,
            marked_for_clear: session_panel
                .sessions
                .iter()
                .map(|session| {
                    session_panel
                        .selected_for_clear
                        .contains(&session.session_id)
                })
                .collect(),
            confirming_clear: matches!(
                session_panel.phase,
                crate::slash::session::RuntimeSessionPanelPhase::ConfirmClear
            ),
        });
    }
    if let Some(mode_panel) = state.control.pending_mode_panel() {
        return Some(RawInputCapture::Mode {
            id: mode_panel.id.clone(),
            option_count: 3,
            selected: mode_panel.selected_option,
        });
    }
    if let Some(config_panel) = state.control.pending_config_panel() {
        return Some(RawInputCapture::Config {
            id: config_panel.id.clone(),
            option_count: 2,
            selected: config_panel.selected_option,
        });
    }
    if let Some(config_language_panel) = state.control.pending_config_language_panel() {
        return Some(RawInputCapture::ConfigLanguage {
            id: config_language_panel.id.clone(),
            option_count: 3,
            selected: config_language_panel.selected_option,
        });
    }

    if state.agent_run.active.is_none() {
        if let Some(consultation) = state.hooks.pending_consultation.as_ref() {
            return Some(RawInputCapture::Consultation {
                id: consultation.card_id.clone(),
            });
        }
    }

    // Hook-action disambiguation panel (#1629): when a hook id collides
    // between shell and agent layers, capture input for the question panel.
    if let Some(capture) = crate::slash::hooks::pending_hook_action_capture(state) {
        return Some(capture);
    }

    // #6717: an active auth flow owns the capture even when an agent question
    // is pending. A question card renders free text in the clear and its
    // Enter goes to the question answer path, so letting it preempt a masked
    // secret field echoes the secret and leaks it to the agent. The question
    // stays pending and takes the capture once auth ends.
    if let Some(capture) = crate::auth::runtime::pending_auth_capture(state) {
        return Some(capture);
    }

    if let Some(capture) = pending_question_capture(state) {
        return Some(capture);
    }

    if let Some(capture) = crate::runtime::evidence_requests::pending_evidence_capture(state) {
        return Some(capture);
    }

    state
        .approvals
        .requests
        .iter()
        .find(|request| request.status == ApprovalRequestStatus::Pending)
        .map(|request| RawInputCapture::Approval {
            id: request.id.clone(),
            action_set: crate::approval::panel::approval_action_set_for(
                request,
                &state.approvals.requests,
            ),
        })
        .or_else(|| crate::runtime::startup::session::initial_question_capture(state))
}

/// Shows the pending question when it owns the raw-input capture but its card
/// is not on screen. A question recorded while an auth flow held the capture
/// stays pending yet unpainted (see `pending_card_capture`); once any auth
/// path releases the capture, this repaints the card so the visible panel
/// matches where keystrokes actually go.
fn sync_pending_question_panel<W: Write>(
    state: &mut InlineState,
    output: &mut W,
) -> std::io::Result<()> {
    let Some(RawInputCapture::Question { id, .. }) = pending_card_capture(state) else {
        return Ok(());
    };
    if state.questions.active_panel_id.as_deref() == Some(id.as_str()) {
        return Ok(());
    }
    let still_pending = state
        .questions
        .items
        .iter()
        .any(|question| question.id == id && question.answer.is_none());
    if !still_pending {
        return Ok(());
    }
    crate::runtime::question_terminal::clear_active_question_panel(state, output)?;
    crate::question::runtime::render_user_questions(state, std::slice::from_ref(&id), output)
}

pub(crate) fn shell_has_active_foreground_command(events: &[ShellEvent]) -> bool {
    let mut active = std::collections::HashSet::new();
    for event in events {
        let Some(command_id) = event.command_id.as_ref() else {
            continue;
        };

        match event.kind {
            ShellEventKind::CommandStarted => {
                active.insert(command_id.as_str());
            }
            ShellEventKind::CommandCompleted
            | ShellEventKind::CommandFailed
            | ShellEventKind::UserInputIntercepted => {
                active.remove(command_id.as_str());
            }
            _ => {}
        }
    }

    !active.is_empty()
}

#[cfg(test)]
mod hook_tests;

#[cfg(test)]
mod tests;
