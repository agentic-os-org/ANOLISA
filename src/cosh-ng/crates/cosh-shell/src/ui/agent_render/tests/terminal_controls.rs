use super::*;
use crate::ui::wrap::sanitize_terminal_text;
use crate::ui::QuestionPanelPresentation;
use std::borrow::Cow;

const CONTROLS: &str = "\u{1b}[2J\u{7}\u{9b}31m\r\tnext\u{2028}tail";

fn assert_inert(text: &str) {
    for forbidden in ['\u{1b}', '\u{7}', '\u{9b}', '\r', '\u{2028}', '\u{2029}'] {
        assert!(
            !text.contains(forbidden),
            "control {forbidden:?} crossed the renderer boundary: {text:?}"
        );
    }
}

#[test]
fn sanitizer_strips_terminal_controls_and_keeps_layout() {
    assert_eq!(sanitize_terminal_text("ok\u{1b}[2J\u{7}\u{9b}31m\r\tnext\u{2028}tail"), "ok[2J31m nexttail");
    assert_eq!(sanitize_terminal_text("first\nsecond\tthird"), "first\nsecond third");
}

#[test]
fn approval_receipt_panel_sanitizes_preview_and_message() {
    let title = format!("Denied {CONTROLS}");
    let id = format!("req {CONTROLS}");
    let subject = format!("tool shell {CONTROLS}");
    let preview = format!("echo {CONTROLS}");
    let message = format!("message {CONTROLS}");
    let model = || ApprovalReceiptPanelModel {
        title: &title,
        negative: true,
        id: &id,
        kind: "Bash tool",
        decision: "denied by user",
        subject: &subject,
        preview: &preview,
        message: &message,
    };

    let plain = RatatuiInlineRenderer::plain_with_width(100)
        .approval_receipt_panel_lines(model())
        .join("\n");
    let styled = RatatuiInlineRenderer::with_width(100)
        .approval_receipt_panel_lines(model())
        .join("\n");

    for text in [&plain, &styled] {
        assert_inert(text);
        assert!(text.contains("Denied [2J31m nexttail"), "{text}");
        assert!(text.contains("req [2J31m nexttail"), "{text}");
        assert!(text.contains("echo [2J31m nexttail"), "{text}");
        assert!(text.contains("message [2J31m nexttail"), "{text}");
    }

    let compact = || ApprovalReceiptPanelModel {
        preview: "",
        message: "",
        ..model()
    };
    let compact_plain = RatatuiInlineRenderer::plain_with_width(100)
        .approval_receipt_panel_lines(compact())
        .join("\n");
    let compact_styled = RatatuiInlineRenderer::with_width(100)
        .approval_receipt_panel_lines(compact())
        .join("\n");
    for text in [&compact_plain, &compact_styled] {
        assert_inert(text);
        assert!(text.contains("Denied [2J31m nexttail"), "{text}");
        assert!(text.contains("req [2J31m nexttail"), "{text}");
    }
    assert!(
        compact_styled.contains("tool shell [2J31m nexttail"),
        "{compact_styled}"
    );
}

#[test]
fn question_panel_sanitizes_question_options_and_custom_answer() {
    let question = format!("Pick {CONTROLS}");
    let options = vec![
        format!("option-a {CONTROLS}"),
        format!("option-b {CONTROLS}"),
    ];
    let custom_answer = format!("custom {CONTROLS}");
    let model = || QuestionPanelModel {
        id: "q-controls",
        question: &question,
        options: &options,
        selected_option: 0,
        selected_options: &[],
        custom_answer: &custom_answer,
        allow_free_text: true,
        selection_mode: QuestionSelectionMode::Single,
        input_feedback: QuestionInputFeedback::None,
    };

    let plain = RatatuiInlineRenderer::plain_with_width(100)
        .question_panel_lines(model())
        .join("\n");
    let styled = RatatuiInlineRenderer::with_width(100)
        .question_panel_lines(model())
        .join("\n");

    for text in [&plain, &styled] {
        assert_inert(text);
        assert!(text.contains("Pick [2J31m nexttail"), "{text}");
        assert!(text.contains("option-a [2J31m nexttail"), "{text}");
        assert!(text.contains("option-b [2J31m nexttail"), "{text}");
        assert!(text.contains("custom [2J31m nexttail"), "{text}");
    }

    let many_options = (0..9)
        .map(|idx| format!("choice-{idx} {CONTROLS}"))
        .collect::<Vec<_>>();
    let bounded_model = || QuestionPanelModel {
        id: "q-bounded-controls",
        question: &question,
        options: &many_options,
        selected_option: 8,
        selected_options: &[],
        custom_answer: &custom_answer,
        allow_free_text: true,
        selection_mode: QuestionSelectionMode::Single,
        input_feedback: QuestionInputFeedback::None,
    };
    let presentation = QuestionPanelPresentation {
        max_rows: Some(10),
        ..Default::default()
    };
    for renderer in [
        RatatuiInlineRenderer::plain_with_width(40),
        RatatuiInlineRenderer::with_width(40),
    ] {
        let lines = renderer.question_panel_lines_with_presentation(bounded_model(), presentation);
        assert!(lines.len() <= 10, "{lines:?}");
        let text = lines.join("\n");
        assert_inert(&text);
        assert!(text.contains("Agent question"), "{text}");
        assert!(text.contains("choice-8 [2J31m nexttail"), "{text}");
    }

    let free_text_model = || QuestionPanelModel {
        id: "q-free-text-controls",
        question: &question,
        options: &[],
        selected_option: 0,
        selected_options: &[],
        custom_answer: &custom_answer,
        allow_free_text: true,
        selection_mode: QuestionSelectionMode::Single,
        input_feedback: QuestionInputFeedback::None,
    };
    for renderer in [
        RatatuiInlineRenderer::plain_with_width(100),
        RatatuiInlineRenderer::with_width(100),
    ] {
        let text = renderer.question_panel_lines(free_text_model()).join("\n");
        assert_inert(&text);
        assert!(text.contains("custom [2J31m nexttail"), "{text}");
    }
}

#[test]
fn activity_surfaces_sanitize_model_authored_text() {
    let subject = format!("subject {CONTROLS}");
    let summary = format!("summary {CONTROLS}");
    let detail = format!("detail {CONTROLS}\nsecond line");
    let details_id = format!("row {CONTROLS}");
    let run_id = format!("run {CONTROLS}");
    let row_model = || ActivityPanelModel {
        rows: vec![ActivityRowModel {
            id: "row-controls",
            kind: "shell",
            status: "completed",
            subject: &subject,
            summary: &summary,
            tool: Some(ActivityToolRowModel {
                kind: ToolPresentationKind::ShellCommand,
                name: "run_shell_command",
                primary: Cow::Owned(format!("primary {CONTROLS}")),
            }),
        }],
    };
    let details_model = || ActivityDetailsPanelModel {
        id: &details_id,
        run_id: &run_id,
        kind: "shell",
        status: "completed",
        subject: &subject,
        summary: &summary,
        detail: &detail,
    };
    let card_model = || ToolInvocationCardModel {
        title: format!("Run {CONTROLS}"),
        status: "success".to_string(),
        density: ToolInvocationDensity::Summary,
        primary: format!("primary {CONTROLS}"),
        result: format!("result {CONTROLS}"),
        metrics: vec![format!("metric {CONTROLS}")],
        action: Some(format!("action {CONTROLS}")),
        debug_ref: Some(format!("debug {CONTROLS}")),
        tone: ToolInvocationTone::Success,
    };

    for renderer in [
        RatatuiInlineRenderer::plain_with_width(100),
        RatatuiInlineRenderer::with_width(100),
    ] {
        let panel = renderer.activity_panel_lines(row_model()).join("\n");
        assert_inert(&panel);
        assert!(panel.contains("primary [2J31m nexttail"), "{panel}");
        assert!(panel.contains("summary [2J31m nexttail"), "{panel}");

        let details = renderer.activity_details_panel_lines(details_model()).join("\n");
        assert_inert(&details);
        assert!(details.contains("row [2J31m nexttail"), "{details}");
        assert!(details.contains("run [2J31m nexttail"), "{details}");
        assert!(details.contains("detail [2J31m nexttail"), "{details}");
        assert!(details.contains("second line"), "{details}");

        let card = renderer.tool_invocation_card_lines(card_model()).join("\n");
        assert_inert(&card);
        for needle in [
            "Run [2J31m nexttail",
            "primary [2J31m nexttail",
            "result [2J31m nexttail",
            "metric [2J31m nexttail",
            "action [2J31m nexttail",
        ] {
            assert!(card.contains(needle), "missing {needle:?}: {card}");
        }
    }
}

#[test]
fn recommendation_panels_sanitize_model_authored_text() {
    let summary = format!("summary {CONTROLS}");
    let commands = vec![format!("echo {CONTROLS}")];
    let panel_title = format!("Recommended {CONTROLS}");
    let action_title = format!("Action {CONTROLS}");
    let panel_model = || RecommendationPanelModel {
        title: &panel_title,
        summary: Some(&summary),
        commands: &commands,
    };
    let primary = format!("primary {CONTROLS}");
    let command = format!("run {CONTROLS}");
    let message = format!("message {CONTROLS}");
    let action_model = || RecommendationActionPanelModel {
        title: &action_title,
        primary: primary.clone(),
        command: Some(&command),
        message: &message,
    };

    for renderer in [
        RatatuiInlineRenderer::plain_with_width(100),
        RatatuiInlineRenderer::with_width(100),
    ] {
        let panel = renderer.recommendation_panel_lines(panel_model()).join("\n");
        assert_inert(&panel);
        assert!(panel.contains("Recommended [2J31m nexttail"), "{panel}");
        assert!(panel.contains("summary [2J31m nexttail"), "{panel}");
        assert!(panel.contains("echo [2J31m nexttail"), "{panel}");

        let action = renderer
            .recommendation_action_panel_lines(action_model())
            .join("\n");
        assert_inert(&action);
        assert!(action.contains("Action [2J31m nexttail"), "{action}");
        assert!(action.contains("primary [2J31m nexttail"), "{action}");
        assert!(action.contains("run [2J31m nexttail"), "{action}");
        assert!(action.contains("message [2J31m nexttail"), "{action}");
    }
}
