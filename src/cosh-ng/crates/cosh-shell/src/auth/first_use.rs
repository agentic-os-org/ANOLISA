use std::io::{self, Write};

use crate::runtime::prelude::{
    AuthResponse, QuestionInputFeedback, QuestionPanelModel, QuestionPanelPresentation,
    QuestionSelectionMode, RatatuiInlineRenderer,
};
use crate::runtime::state::InlineState;

use super::capture::{auth_capture_id, matches_auth_capture};
use super::prompt::{clear_active_auth_panel, render_current_auth_panel};
use super::runtime::{AuthBackend, AuthPhase};

pub(super) fn pending(state: &InlineState) -> bool {
    state.auth.state.as_ref().is_some_and(|auth| {
        auth.phase == AuthPhase::SelectingProvider
            && auth
                .providers
                .iter()
                .map(|provider| provider.id.as_str())
                .eq(["aliyun_oauth_browser", "cosh_configure_model"])
    })
}

pub(super) fn handles(state: &InlineState) -> bool {
    pending(state)
}

pub(super) fn begin_login<W: Write>(
    adapter: &crate::adapter::AdapterInstance,
    state: &mut InlineState,
    output: &mut W,
) -> io::Result<()> {
    let zh = state.language == crate::config::Language::ZhCn;
    if super::oauth_task::advertised(state) && super::oauth_task::start(adapter, state).is_ok() {
        clear_active_auth_panel(state, output)?;
        return render_current_auth_panel(state, output);
    }
    let message = if local_login_available() {
        if zh {
            "登录尚未就绪，本次未启动授权。"
        } else {
            "Sign-in is not ready; authorization was not started."
        }
    } else if zh {
        "当前终端不支持本机浏览器登录，本次未启动授权。"
    } else {
        "Browser login is unavailable here; authorization was not started."
    };
    if let Some(auth) = state.auth.state.as_mut() {
        auth.error_message = Some(message.into());
        auth.field_capture_revision = auth.field_capture_revision.saturating_add(1);
    }
    clear_active_auth_panel(state, output)?;
    render_current_auth_panel(state, output)
}

pub(super) fn local_login_available() -> bool {
    cfg!(any(target_os = "linux", target_os = "macos"))
        && std::env::var_os("SSH_CONNECTION").is_none()
        && std::env::var_os("SSH_TTY").is_none()
}

pub(super) fn default_selection(state: &InlineState) -> usize {
    if super::oauth_task::advertised_for(state, AuthBackend::ActiveRun) || local_login_available() {
        0
    } else {
        1
    }
}

pub(super) fn render<W: Write>(state: &mut InlineState, output: &mut W) -> io::Result<()> {
    let auth = state.auth.state.as_ref().expect("first-use state");
    let zh = state.language == crate::config::Language::ZhCn;
    let ready = super::oauth_task::advertised(state);
    let unsupported = !ready && !local_login_available();
    let introduction = if unsupported {
        if zh {
            "当前终端不支持本机浏览器登录。请配置其他模型。原问题尚未发送。"
        } else {
            "Browser login is unavailable in this terminal. Configure another model; your question has not been sent."
        }
    } else if zh {
        "原问题尚未发送。将使用浏览器授权的账号，登录后回答原问题。"
    } else {
        "Your question has not been sent. Login uses the browser-authorized account, then answers your question."
    };
    let question = auth.error_message.as_deref().unwrap_or(introduction);
    let mut options: Vec<String> = if zh {
        ["阿里云登录 · 默认浏览器", "配置其他模型"]
    } else {
        ["Alibaba Cloud · Default browser", "Configure another model"]
    }
    .into_iter()
    .map(str::to_owned)
    .collect();
    let unavailable = if unsupported {
        if zh {
            "（当前终端不可用）"
        } else {
            " (unavailable here)"
        }
    } else if zh {
        "（登录待就绪）"
    } else {
        " (sign-in pending)"
    };
    if !ready {
        for option in options.iter_mut().take(1) {
            option.push_str(unavailable);
        }
    }
    let panel_id = auth_capture_id(auth);
    let height = RatatuiInlineRenderer::for_terminal()
        .with_language(state.language)
        .write_question_panel_with_presentation(
            output,
            QuestionPanelModel {
                id: &panel_id,
                question,
                options: &options,
                selected_option: auth.selected_provider,
                selected_options: &[],
                custom_answer: "",
                allow_free_text: false,
                selection_mode: QuestionSelectionMode::Single,
                input_feedback: QuestionInputFeedback::Disabled,
            },
            QuestionPanelPresentation {
                title: Some(if zh {
                    "选择 AI 接入方式"
                } else {
                    "Choose AI access"
                }),
                instruction: Some(if zh {
                    "左/右选择 · Enter 确认 · Esc 取消"
                } else {
                    "Left/Right select · Enter confirm · Esc cancel"
                }),
                max_rows: ratatui::crossterm::terminal::size()
                    .ok()
                    .map(|(_, rows)| rows),
                ..Default::default()
            },
        )?;
    state.questions.active_panel_height = height;
    state.questions.active_panel_id = Some(panel_id);
    state.auth.oauth_panel_size = ratatui::crossterm::terminal::size().ok();
    Ok(())
}

pub(super) fn answer<W: Write>(
    adapter: &crate::adapter::AdapterInstance,
    state: &mut InlineState,
    id: &str,
    output: &mut W,
) -> io::Result<bool> {
    if !pending(state)
        || !state
            .auth
            .state
            .as_ref()
            .is_some_and(|auth| matches_auth_capture(auth, id))
    {
        return Ok(false);
    }
    if state
        .auth
        .state
        .as_ref()
        .is_some_and(|auth| auth.selected_provider == 0)
    {
        let zh = state.language == crate::config::Language::ZhCn;
        let message = if super::oauth_task::advertised(state) {
            if super::oauth_task::start(adapter, state).is_ok() {
                clear_active_auth_panel(state, output)?;
                return render_current_auth_panel(state, output).map(|()| true);
            }
            if zh {
                "无法启动本机授权任务，可返回重试。"
            } else {
                "Could not start local sign-in. Return to retry."
            }
        } else if !local_login_available() {
            if zh {
                "当前终端不支持本机浏览器登录，可选择配置其他模型。未打开浏览器，问题未发送。"
            } else {
                "Browser login is unavailable here. Configure another model. No browser opened; your question was not sent."
            }
        } else if zh {
            "当前入口尚未开放浏览器登录，未启动授权。请选择配置其他模型，或按 Esc 取消。"
        } else {
            "Browser login is not available in this entry. Login was not started. Configure another model or press Esc to cancel."
        };
        let auth = state.auth.state.as_mut().expect("first-use state");
        auth.error_message = Some(message.into());
        auth.field_capture_revision = auth.field_capture_revision.saturating_add(1);
        clear_active_auth_panel(state, output)?;
        render_current_auth_panel(state, output)?;
        return Ok(true);
    }
    clear_active_auth_panel(state, output)?;
    let auth = state.auth.state.take().expect("first-use state");
    let result = state
        .agent_run
        .active
        .as_ref()
        .ok_or_else(|| "original question is no longer active".to_owned())
        .and_then(|run| {
            run.handle.respond_auth(AuthResponse {
                request_id: auth.request_id.clone(),
                provider_id: "cosh_configure_model".into(),
                provider_type: None,
                values: Default::default(),
                persist: false,
            })
        });
    super::active_submission::finish_active_submission(
        result,
        &auth.id,
        &mut state.auth.completed_ids,
        state.language,
        output,
    )?;
    Ok(true)
}
