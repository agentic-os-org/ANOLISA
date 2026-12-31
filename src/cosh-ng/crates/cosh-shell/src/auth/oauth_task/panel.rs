use super::*;

pub(in crate::auth) fn render<W: Write>(
    state: &mut InlineState,
    output: &mut W,
    terminal_rows: Option<u16>,
) -> io::Result<()> {
    let Some(task) = state.auth.oauth_task.as_ref() else {
        return Ok(());
    };
    let zh = state.language == Language::ZhCn;
    let text = match (task.stage, zh, task.run_id.is_some()) {
        (Stage::Preparing, true, _) => "正在准备浏览器授权。",
        (Stage::Preparing, false, _) => "Preparing browser sign-in.",
        (Stage::Waiting, true, _) => "已请求默认浏览器打开，请完成授权后回到终端。",
        (Stage::Waiting, false, _) => {
            "Browser launch requested. Complete authorization, then return here."
        }
        (Stage::Saving, true, true) => "正在安全保存；取消后不发送原问题。",
        (Stage::Saving, false, true) => "Saving securely. Cancelling won't send the question.",
        (Stage::Saving, true, false) => "正在安全保存登录。",
        (Stage::Saving, false, false) => "Saving sign-in securely.",
    };
    let height = RatatuiInlineRenderer::for_terminal()
        .with_language(state.language)
        .write_question_panel_with_presentation(
            output,
            QuestionPanelModel {
                id: &task.id,
                question: text,
                options: &[],
                selected_option: 0,
                selected_options: &[],
                custom_answer: "",
                allow_free_text: false,
                selection_mode: QuestionSelectionMode::Single,
                input_feedback: QuestionInputFeedback::Disabled,
            },
            QuestionPanelPresentation {
                title: Some(if zh {
                    "阿里云账号登录"
                } else {
                    "Alibaba Cloud sign-in"
                }),
                instruction: Some(if zh { "Esc 取消" } else { "Esc cancel" }),
                max_rows: terminal_rows,
                ..Default::default()
            },
        )?;
    state.questions.active_panel_height = height;
    state.questions.active_panel_id = Some(task.id.clone());
    state.auth.oauth_panel_size = ratatui::crossterm::terminal::size().ok();
    output.flush()
}
