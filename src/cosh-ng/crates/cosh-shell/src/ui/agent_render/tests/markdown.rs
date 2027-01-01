use super::*;
use crate::ui::agent_render::markdown::MarkdownRenderModel;
use ratatui::style::{Color, Modifier};

#[test]
fn markdown_text_does_not_insert_wide_char_placeholders() {
    let lines =
        RatatuiInlineRenderer::with_width(40).markdown_text_lines("你好！我是 Shell 助手。");

    assert!(lines.iter().any(|line| line.contains("你好")));
    assert!(!lines.iter().any(|line| line.contains("你 好")));
}

#[test]
fn markdown_text_joins_soft_wrapped_paragraph_lines() {
    let lines = RatatuiInlineRenderer::with_width(90).markdown_text_lines(
        "The Agent answer spans\nmultiple source lines with 中文内容\nbut should render as one paragraph.",
    );
    let text = lines.join("\n");

    assert!(
        text.contains(
            "The Agent answer spans multiple source lines with 中文内容 but should render as one"
        ),
        "{text}"
    );
    assert!(text.contains("paragraph."), "{text}");
    assert!(!text.contains("spans\nmultiple"), "{text}");
    assert_rendered_width(&text, 86);
}

#[test]
fn markdown_text_renders_fenced_code_as_indented_commands() {
    let lines = RatatuiInlineRenderer::with_width(60).markdown_text_lines(
        "可以运行：\n\n```bash\nif test -d crates; then\n  cargo test --package cosh-shell\nfi\ngit status\n```",
    );

    assert!(lines.iter().any(|line| line == "可以运行："));
    assert!(lines.iter().any(|line| line.starts_with("┌ code: bash")));
    assert!(lines
        .iter()
        .any(|line| line.contains("│ if test -d crates; then")));
    assert!(lines
        .iter()
        .any(|line| line.contains("│   cargo test --package cosh-shell")));
    assert!(lines.iter().any(|line| line.contains("│ fi")));
    assert!(lines.iter().any(|line| line.contains("│ git status")));
    assert!(lines.iter().any(|line| line.starts_with("└")));
    assert!(!lines.iter().any(|line| line.contains("```")));
}

#[test]
fn markdown_code_block_uses_zh_catalog_label_without_translating_language() {
    let rich = RatatuiInlineRenderer::with_width(60)
        .with_language(crate::Language::ZhCn)
        .markdown_text_lines("```bash\necho ok\n```")
        .join("\n");
    let plain = RatatuiInlineRenderer::plain_with_width(60)
        .with_language(crate::Language::ZhCn)
        .markdown_text_lines("```\necho ok\n```")
        .join("\n");

    assert!(rich.contains("┌ 代码: bash"), "{rich}");
    assert!(rich.contains("│ echo ok"), "{rich}");
    assert!(plain.contains("+-- 代码"), "{plain}");
    assert!(plain.contains("| echo ok"), "{plain}");
    assert!(!rich.contains("code:"), "{rich}");
    assert!(!plain.contains("+-- code"), "{plain}");
}

#[test]
fn markdown_text_renders_indented_code_as_code_block() {
    let lines = RatatuiInlineRenderer::with_width(58).markdown_text_lines(
        "建议执行：\n\n    cargo test --package cosh-shell\n    git status --short\n\n完成后继续分析。",
    );
    let text = lines.join("\n");

    assert!(text.contains("建议执行："), "{text}");
    assert!(text.contains("┌ code "), "{text}");
    assert!(text.contains("│ cargo test --package cosh-shell"), "{text}");
    assert!(text.contains("│ git status --short"), "{text}");
    assert!(text.contains("完成后继续分析。"), "{text}");
    assert!(!text.contains("    cargo test"), "{text}");
    assert_rendered_width(&text, 54);
}

#[test]
fn markdown_text_wraps_indented_code_without_dropping_indent() {
    let lines = RatatuiInlineRenderer::with_width(40)
        .markdown_text_lines("```bash\n  echo very-long-shell-token-for-wrapping\n```");
    let text = lines.join("\n");

    assert!(
        text.contains("│   echo very-long-shell-token-for"),
        "{text}"
    );
    assert!(
        text.lines().any(|line| line.contains("│   -wrapping")),
        "{text}"
    );
    assert_rendered_width(&text, 36);
}

#[test]
fn markdown_text_keeps_pipe_tables_readable_in_narrow_width() {
    let markdown = "内存占用 Top 10 分析:\n\
        | 排名 | 进程 | RSS (MB) | 说明 |\n\
        | --- | --- | --- | --- |\n\
        | 1 | Virtualization.VirtualMachine | ~1470 MB | 虚拟机进程，最大内存消耗者 |\n\
        | 2 | Qoder Helper Renderer | ~408 MB | Qoder 渲染进程 |\n\
        关键发现：Qoder 占用最多。";
    let lines = RatatuiInlineRenderer::with_width(54).markdown_text_lines(markdown);
    let text = lines.join("\n");

    assert!(text.contains("内存占用 Top 10 分析:"), "{text}");
    assert!(text.contains("┌ table"), "{text}");
    assert!(text.contains("│排名  进程"), "{text}");
    assert!(text.contains("Virtualizatio"), "{text}");
    assert!(text.contains("VirtualMachine"), "{text}");
    assert!(text.contains("Qoder Helper"), "{text}");
    assert!(text.contains("nderer"), "{text}");
    assert!(text.contains("关键发现：Qoder 占用最多。"), "{text}");
    assert!(
        !text.contains(
            "| 1 | Virtualization.VirtualMachine | ~1470 MB | 虚拟机进程，最大内存消耗者 |"
        ),
        "{text}"
    );
    assert!(!text.contains("| --- | --- | --- | --- |"), "{text}");
    assert_rendered_width(&text, 50);
}

#[test]
fn markdown_table_uses_zh_catalog_label_without_translating_cells() {
    let markdown = "| Command | Result |\n| --- | --- |\n| git status | clean |";
    let text = RatatuiInlineRenderer::with_width(64)
        .with_language(crate::Language::ZhCn)
        .markdown_text_lines(markdown)
        .join("\n");

    assert!(text.contains("┌ 表格"), "{text}");
    assert!(text.contains("│Command"), "{text}");
    assert!(text.contains("git status"), "{text}");
    assert!(!text.contains("┌ table"), "{text}");
}

#[test]
fn markdown_agent_table_does_not_overexpand_outer_card_width() {
    let renderer = RatatuiInlineRenderer::with_width(200);
    let mut output = Vec::new();

    renderer
        .write_markdown_text(
            &mut output,
            "内存占用 Top 10 分析:\n\n\
             | 排名 | 进程 | RSS (MB) | 说明 |\n\
             | --- | --- | --- | --- |\n\
             | 1 | Virtualization.VirtualMachine | ~1470 MB | 虚拟机进程，最大内存消耗者 |\n\
             | 2 | ps aux \\| grep cosh | ~42 MB | escaped pipe 应保留在单元格中 |\n\n\
             关键发现：Qoder 占用最多。",
        )
        .expect("render markdown table");

    let text = String::from_utf8(output).expect("utf8 output");
    assert!(text.contains("│ ┌ table"), "{text}");
    assert_rendered_width(&text, 160);
}

#[test]
fn markdown_agent_table_keeps_nested_borders_aligned_with_cjk_and_emoji() {
    let renderer = RatatuiInlineRenderer::with_width(74);
    let mut output = Vec::new();

    renderer
        .write_markdown_text(
            &mut output,
            "系统分析结果:\n\n\
             | 项目 | 状态 | 说明 |\n\
             | --- | --- | --- |\n\
             | CPU 🧪 | 正常 | 负载较低，继续观察 |\n\
             | 中文路径 | /tmp/cosh-shell-中文.md | escaped pipe: ps aux \\| grep cosh |\n\n\
             结论：表格应稳定嵌入 Agent 卡片。",
        )
        .expect("render markdown table");

    let text = String::from_utf8(output).expect("utf8 output");
    assert!(text.contains("│ ┌ table"), "{text}");
    assert!(text.contains("CPU 🧪"), "{text}");
    assert!(text.contains("/tmp/cosh-shell-中文.md"), "{text}");
    assert!(text.contains("ps aux | grep cosh"), "{text}");
    assert!(text.contains("结论：表格应稳定嵌入 Agent 卡片。"), "{text}");
    assert_rendered_width(&text, 74);
    assert!(assert_box_lines_same_width(&text) <= 74, "{text}");
}

#[test]
fn markdown_table_accepts_short_separator_rows() {
    // GFM requires only one hyphen per separator cell, colons optional.
    for separator in ["| - | - |", "| -- | -- |", "| :- | -: |", "|:-:|:-:|"] {
        let markdown = format!("| Command | Result |\n{separator}\n| git status | clean |");
        let text = RatatuiInlineRenderer::with_width(64)
            .markdown_text_lines(&markdown)
            .join("\n");
        assert!(text.contains("\u{250c} table"), "{separator}: {text}");
        assert!(text.contains("git status"), "{separator}: {text}");
        assert!(!text.contains(separator), "{separator}: {text}");
    }
}

#[test]
fn markdown_table_with_mismatched_separator_cells_stays_text() {
    // GFM requires the header and delimiter rows to have the same number
    // of cells, also for compact separator rows.
    let markdown = "| Command | Result |\n| - |\n| git status | clean |";
    let text = RatatuiInlineRenderer::with_width(64)
        .markdown_text_lines(markdown)
        .join("\n");
    assert!(!text.contains("\u{250c} table"), "{text}");
    assert!(text.contains("| - |"), "{text}");
    assert!(text.contains("git status"), "{text}");
}

#[test]
fn markdown_text_keeps_pipe_output_without_separator_as_text() {
    let markdown = "内存占用 Top 10 分析:\n\
        | 1 | Virtualization.VirtualMachine | ~1470 MB |\n\
        | 2 | Node | ~572 MB |\n\
        关键发现：这些行是 shell 输出，不是 Markdown 表格。";
    let lines = RatatuiInlineRenderer::with_width(100).markdown_text_lines(markdown);
    let text = lines.join("\n");

    assert!(text.contains("内存占用 Top 10 分析:"), "{text}");
    assert!(
        text.contains("| 1 | Virtualization.VirtualMachine | ~1470 MB |"),
        "{text}"
    );
    assert!(text.contains("| 2 | Node | ~572 MB |"), "{text}");
    assert!(
        text.contains("关键发现：这些行是 shell 输出，不是 Markdown 表格。"),
        "{text}"
    );
    assert!(!text.contains("┌ table"), "{text}");
    assert_rendered_width(&text, 96);
}

#[test]
fn markdown_table_without_outer_pipes_renders_as_table() {
    // GFM tables may omit the outer pipes on every row, or on some rows
    // only; the inner pipes still separate the cells.
    let markdown =
        "Command | Result\n--- | ---\ngit status | clean\n| pwd | /tmp\n\n- run a | b first";
    let lines = RatatuiInlineRenderer::with_width(64).markdown_text_lines(markdown);
    let text = lines.join("\n");

    assert!(text.contains("┌ table"), "{text}");
    assert!(text.contains("Command"), "{text}");
    assert!(text.contains("git status"), "{text}");
    assert!(text.contains("clean"), "{text}");
    assert!(text.contains("pwd"), "{text}");
    assert!(!text.contains("--- | ---"), "{text}");
    assert!(!text.contains("git status | clean"), "{text}");
    // A list item that merely contains a pipe stays a list item.
    assert!(text.contains("• run a | b first"), "{text}");
}

#[test]
fn markdown_table_without_outer_pipes_mismatched_cells_stays_text() {
    // GFM requires the header and delimiter rows to have the same number
    // of cells, also without outer pipes.
    let markdown = "Command | Result | Extra\n--- | ---\ngit status | clean";
    let text = RatatuiInlineRenderer::with_width(64)
        .markdown_text_lines(markdown)
        .join("\n");
    assert!(!text.contains("\u{250c} table"), "{text}");
    assert!(text.contains("Command | Result | Extra"), "{text}");
}

#[test]
fn markdown_prose_with_pipe_joins_paragraph_without_separator() {
    // A pipe line that is not a table keeps soft-wrapped paragraph
    // joining, including a pipe inside inline code.
    for markdown in [
        "Use a | b\nand continue",
        "Use `a | b`\nand continue",
        "Intro text\nUse a | b\nand continue",
    ] {
        let lines = RatatuiInlineRenderer::with_width(64).markdown_text_lines(markdown);
        assert_eq!(lines.len(), 1, "{markdown}: {lines:?}");
        assert!(lines[0].contains("and continue"), "{markdown}: {lines:?}");
        assert!(!lines[0].contains("\u{250c} table"), "{markdown}: {lines:?}");
    }
}

#[test]
fn markdown_pipe_lines_without_separator_stop_before_plain_prose() {
    // Only pipe-led lines stay standalone; a prose line that merely
    // contains a pipe keeps joining its paragraph.
    let markdown = "leading\n| header |\nsome prose | with pipe\nand continue";
    let lines = RatatuiInlineRenderer::with_width(64).markdown_text_lines(markdown);
    assert!(
        lines
            .iter()
            .any(|line| line.contains("some prose | with pipe and continue")),
        "{lines:?}"
    );
}

#[test]
fn markdown_table_without_outer_pipes_accepts_single_hyphen_delimiter() {
    let markdown = "Command | Result\n- | -\ngit status | clean";
    let text = RatatuiInlineRenderer::with_width(64)
        .markdown_text_lines(markdown)
        .join("\n");
    assert!(text.contains("\u{250c} table"), "{text}");
    assert!(!text.contains("- | -"), "{text}");
    assert!(!text.contains("git status | clean"), "{text}");
}

#[test]
fn markdown_table_without_outer_pipes_keeps_adjacent_prose_and_list_outside() {
    // No blank lines: the prose before and the list item after the table
    // stay outside it.
    let markdown = "Intro text\nCommand | Result\n--- | ---\ngit status | clean\n- run a | b first";
    let lines = RatatuiInlineRenderer::with_width(64).markdown_text_lines(markdown);
    let text = lines.join("\n");
    assert!(text.contains("\u{250c} table"), "{text}");
    assert!(
        lines
            .iter()
            .any(|line| line.contains("Intro text") && !line.contains("Command")),
        "{text}"
    );
    assert!(!text.contains("Command | Result"), "{text}");
    assert!(text.contains("\u{2022} run a | b first"), "{text}");
}

#[test]
fn markdown_text_table_keeps_escaped_pipes_inside_cells() {
    let markdown = "| 命令 | 说明 |\n\
        | --- | --- |\n\
        | ps aux \\| grep cosh | 管道只作为文本展示 |";
    let lines = RatatuiInlineRenderer::with_width(64).markdown_text_lines(markdown);
    let text = lines.join("\n");

    assert!(text.contains("ps aux | grep cosh"), "{text}");
    assert!(text.contains("管道只作为文本展示"), "{text}");
    assert_eq!(text.matches("ps aux").count(), 1, "{text}");
    assert_rendered_width(&text, 60);
}

#[test]
fn markdown_table_keeps_literal_backslashes_in_cells() {
    // (cell source, rendered cell); GitHub renders the same text.
    let cells = [
        (r"`grep -E '\.log$'`", r"grep -E '\.log$'"),
        (r"C:\Users\bob", r"C:\Users\bob"),
        (r"SELECT \*", "SELECT *"),
        (r"`ps \| wc`", "ps | wc"),
        (r"ps \| wc -l", "ps | wc -l"),
        (r"`a\\|b`", r"a\|b"),
        (r"tail\", r"tail\"),
        (r"`end\`", r"end\"),
    ];
    let mut markdown = "| Source | Next |\n| --- | --- |".to_string();
    for (source, _) in cells {
        markdown.push_str(&format!("\n| {source} | next |"));
    }

    let plain = RatatuiInlineRenderer::plain_with_width(70).markdown_text_lines(&markdown);
    let rows = plain
        .iter()
        .filter_map(|line| line.strip_prefix("| ")?.strip_suffix("| next |"))
        .map(str::trim_end)
        .collect::<Vec<_>>();
    assert_eq!(rows, cells.map(|(_, rendered)| rendered), "{plain:?}");

    let rich = RatatuiInlineRenderer::with_width(70)
        .markdown_text_lines(&markdown)
        .join("\n");
    for (source, rendered) in cells {
        assert!(rich.contains(rendered), "{source}: {rich}");
    }
}

#[test]
fn markdown_table_keeps_empty_edge_cells() {
    // An empty first or last cell written without spaces (||beta|,
    // |alpha||) is still a cell; only the outer pipes are delimiters.
    let markdown = "| Name | Note |\n| --- | --- |\n|alpha||\n||beta|";
    let lines = RatatuiInlineRenderer::plain_with_width(40).markdown_text_lines(markdown);
    let text = lines.join("\n");

    assert!(text.contains("| alpha"), "{text}");
    assert!(
        lines.iter().any(|line| line.starts_with("| ") && line.contains("beta")),
        "{text}"
    );
    // Both data rows keep two cells, so beta stays in the second column:
    // its line starts with an empty first cell.
    let beta = lines.iter().find(|line| line.contains("beta")).unwrap();
    assert_eq!(
        beta.split('|').nth(1).map(str::trim),
        Some(""),
        "{beta}"
    );
}

#[test]
fn plain_markdown_text_keeps_ascii_table_fallback() {
    let markdown = "| 命令 | 说明 |\n\
        | --- | --- |\n\
        | ps aux \\| grep cosh | 管道只作为文本展示 |";
    let lines = RatatuiInlineRenderer::plain_with_width(64).markdown_text_lines(markdown);
    let text = lines.join("\n");

    assert!(text.contains("+"), "{text}");
    assert!(text.contains("| 命令"), "{text}");
    assert!(text.contains("ps aux | grep cosh"), "{text}");
    assert!(!text.contains("┌ table"), "{text}");
    assert_rendered_width(&text, 60);
}

#[test]
fn plain_markdown_text_keeps_quote_marker_fallback() {
    let lines = RatatuiInlineRenderer::plain_with_width(40)
        .markdown_text_lines("> **注意**: `ls ccc` 没有匹配项");
    let text = lines.join("\n");

    assert!(text.contains("> 注意: ls ccc 没有匹配项"), "{text}");
    assert!(!text.contains("│"), "{text}");
    assert_rendered_width(&text, 40);
}

#[test]
fn markdown_text_compacts_blank_lines_for_shell_scrollback() {
    let lines = RatatuiInlineRenderer::with_width(60)
        .markdown_text_lines("# Title\n\n- first\n\n```bash\necho ok\n```\n\nDone");

    assert_eq!(
        lines,
        vec![
            "Title".to_string(),
            "────────────────────────────────────────────────────────".to_string(),
            "• first".to_string(),
            "┌ code: bash ──────────────────────────────────────────┐".to_string(),
            "│ echo ok                                              │".to_string(),
            "└──────────────────────────────────────────────────────┘".to_string(),
            "Done".to_string(),
        ]
    );
}

#[test]
fn markdown_stream_renders_stable_blocks_before_finish() {
    let renderer = RatatuiInlineRenderer::with_width(80);
    let mut stream = renderer.stream_markdown_agent();
    let mut output = Vec::new();

    stream
        .write_delta(&mut output, "# Project check\n\n- Run `git status`")
        .unwrap();
    let first = String::from_utf8(output.clone()).unwrap();
    assert!(first.contains("╭ Agent"), "{first}");
    assert!(first.contains("│ Project check"), "{first}");
    assert!(first.contains("│ ─────────────────"), "{first}");
    assert!(!first.contains("git status"), "{first}");
    assert!(!first.contains("╰─"), "{first}");

    stream
        .write_delta(
            &mut output,
            "\n\n```bash\ncargo test --package cosh-shell\n```\n\n",
        )
        .unwrap();
    stream.finish(&mut output, None).unwrap();
    let text = String::from_utf8(output).unwrap();

    assert!(text.contains("│ • Run git status"), "{text}");
    assert!(text.contains("│ ┌ code: bash"), "{text}");
    assert!(
        text.contains("│ │ cargo test --package cosh-shell"),
        "{text}"
    );
    assert!(!text.contains("# Project check"), "{text}");
    assert!(!text.contains("```"), "{text}");
    assert!(text.contains("╰─"), "{text}");
}

#[test]
fn markdown_stream_keeps_complete_fence_with_internal_blank_line_intact() {
    let renderer = RatatuiInlineRenderer::with_width(60);
    let mut stream = renderer.stream_markdown_agent();
    let mut output = Vec::new();
    stream
        .write_delta(
            &mut output,
            "```sh\nfirst\n\nsecond\n```\nafter",
        )
        .unwrap();
    stream.finish(&mut output, None).unwrap();
    let text = String::from_utf8(output).unwrap();

    assert!(text.contains("│ ┌ code: sh"), "{text}");
    assert!(text.contains("│ │ first"), "{text}");
    assert!(text.contains("│ │ second"), "{text}");
    assert!(text.contains("│ after"), "{text}");
    assert!(!text.contains("│ │ after"), "{text}");
    assert_eq!(text.matches("┌ code:").count(), 1, "{text}");
}

#[test]
fn markdown_stream_keeps_complete_fence_across_sentence_boundary_intact() {
    let renderer = RatatuiInlineRenderer::with_width(60);
    let mut stream = renderer.stream_markdown_agent();
    let mut output = Vec::new();
    stream
        .write_delta(
            &mut output,
            "```text\n第一条完整说明。\nnext\n```\nafter",
        )
        .unwrap();
    stream.finish(&mut output, None).unwrap();
    let text = String::from_utf8(output).unwrap();

    assert!(text.contains("│ ┌ code: text"), "{text}");
    assert!(text.contains("│ │ 第一条完整说明。"), "{text}");
    assert!(text.contains("│ │ next"), "{text}");
    assert!(text.contains("│ after"), "{text}");
    assert!(!text.contains("│ │ after"), "{text}");
    assert_eq!(text.matches("┌ code:").count(), 1, "{text}");
}

#[test]
fn markdown_stream_flushes_stable_intro_before_fence_with_internal_blank_line() {
    let renderer = RatatuiInlineRenderer::with_width(60);
    let mut stream = renderer.stream_markdown_agent();
    let mut output = Vec::new();
    stream
        .write_delta(
            &mut output,
            "intro\n\n```sh\nfirst\n\nsecond\n```\nafter",
        )
        .unwrap();
    let before_finish = String::from_utf8(output.clone()).unwrap();
    assert!(before_finish.contains("│ intro"), "{before_finish}");
    assert!(!before_finish.contains("┌ code:"), "{before_finish}");

    stream.finish(&mut output, None).unwrap();
    let text = String::from_utf8(output).unwrap();
    assert!(text.contains("│ │ first"), "{text}");
    assert!(text.contains("│ │ second"), "{text}");
    assert!(text.contains("│ after"), "{text}");
    assert_eq!(text.matches("┌ code:").count(), 1, "{text}");
}

#[test]
fn markdown_stream_flushes_stable_intro_before_unterminated_fence() {
    let renderer = RatatuiInlineRenderer::with_width(80);
    let mut stream = renderer.stream_markdown_agent();
    let mut output = Vec::new();
    stream
        .write_delta(&mut output, "intro\n\n```sh\nfirst\n")
        .unwrap();
    let before_finish = String::from_utf8(output.clone()).unwrap();
    assert!(before_finish.contains("│ intro"), "{before_finish}");
    assert!(!before_finish.contains("┌ code:"), "{before_finish}");

    stream.finish(&mut output, None).unwrap();
    let text = String::from_utf8(output).unwrap();
    assert!(text.contains("│ │ first"), "{text}");
    assert_eq!(text.matches("┌ code:").count(), 1, "{text}");
}

#[test]
fn markdown_stream_flushes_stable_sentence_before_fence() {
    let renderer = RatatuiInlineRenderer::with_width(80);
    let mut stream = renderer.stream_markdown_agent();
    let mut output = Vec::new();
    stream
        .write_delta(
            &mut output,
            "This is a sufficiently long stable intro。\n```text\n第一条。\n```\nafter",
        )
        .unwrap();
    let before_finish = String::from_utf8(output.clone()).unwrap();
    assert!(
        before_finish.contains("│ This is a sufficiently long stable intro。"),
        "{before_finish}"
    );
    assert!(!before_finish.contains("┌ code:"), "{before_finish}");

    stream.finish(&mut output, None).unwrap();
    let text = String::from_utf8(output).unwrap();
    assert!(text.contains("│ │ 第一条。"), "{text}");
    assert!(text.contains("│ after"), "{text}");
    assert!(!text.contains("│ │ after"), "{text}");
    assert_eq!(text.matches("┌ code:").count(), 1, "{text}");
}

#[test]
fn markdown_stream_keeps_fence_info_string_sentence_out_of_split_candidates() {
    let renderer = RatatuiInlineRenderer::with_width(80);
    let mut stream = renderer.stream_markdown_agent();
    let mut output = Vec::new();
    stream
        .write_delta(
            &mut output,
            "```text 示例代码标题。\nfirst\n```\nafter",
        )
        .unwrap();
    let before_finish = String::from_utf8(output.clone()).unwrap();
    assert!(!before_finish.contains("┌ code:"), "{before_finish}");
    assert!(!before_finish.contains("│ first"), "{before_finish}");

    stream.finish(&mut output, None).unwrap();
    let text = String::from_utf8(output).unwrap();
    assert!(text.contains("┌ code: text"), "{text}");
    assert!(text.contains("│ │ first"), "{text}");
    assert!(text.contains("│ after"), "{text}");
    assert!(!text.contains("│ │ after"), "{text}");
    assert_eq!(text.matches("┌ code:").count(), 1, "{text}");
}

#[test]
fn markdown_stream_flushes_stable_list_item_before_fence() {
    let renderer = RatatuiInlineRenderer::with_width(80);
    let mut stream = renderer.stream_markdown_agent();
    let mut output = Vec::new();
    stream
        .write_delta(&mut output, "- intro\n```sh\n- inside\n```")
        .unwrap();
    let before_finish = String::from_utf8(output.clone()).unwrap();
    assert!(before_finish.contains("│ • intro"), "{before_finish}");
    assert!(!before_finish.contains("┌ code:"), "{before_finish}");

    stream.finish(&mut output, None).unwrap();
    let text = String::from_utf8(output).unwrap();
    assert!(text.contains("│ │ - inside"), "{text}");
    assert!(!text.contains("│ │ - intro"), "{text}");
    assert_eq!(text.matches("┌ code:").count(), 1, "{text}");
}

#[test]
fn markdown_stream_flushes_complete_list_lines_before_finish() {
    let renderer = RatatuiInlineRenderer::with_width(80);
    let mut stream = renderer.stream_markdown_agent();
    let mut output = Vec::new();

    stream
        .write_delta(&mut output, "- `cargo build` — 编译项目\n- `cargo test`")
        .unwrap();
    let first = String::from_utf8(output.clone()).unwrap();

    assert!(first.contains("│ • cargo build — 编译项目"), "{first}");
    assert!(!first.contains("cargo test"), "{first}");
    assert!(!first.contains('`'), "{first}");
    assert!(!first.contains("╰─"), "{first}");
}

#[test]
fn markdown_stream_buffers_soft_wrapped_paragraph_until_blank_or_finish() {
    let renderer = RatatuiInlineRenderer::with_width(90);
    let mut stream = renderer.stream_markdown_agent();
    let mut output = Vec::new();

    stream
        .write_delta(&mut output, "# Streaming paragraph\n\nThis answer starts\n")
        .unwrap();
    let first = String::from_utf8(output.clone()).unwrap();
    assert!(first.contains("│ Streaming paragraph"), "{first}");
    assert!(!first.contains("This answer starts"), "{first}");

    stream
        .write_delta(
            &mut output,
            "and continues on another source line with 中文内容.\n\nDone.",
        )
        .unwrap();
    stream.finish(&mut output, None).unwrap();
    let text = String::from_utf8(output).unwrap();

    assert!(
        text.contains("│ This answer starts and continues on another source line with 中文内容."),
        "{text}"
    );
    assert!(!text.contains("starts\n│ and continues"), "{text}");
    assert!(text.contains("│ Done."), "{text}");
}

#[test]
fn markdown_stream_buffers_table_until_blank_line_or_finish() {
    let renderer = RatatuiInlineRenderer::with_width(90);
    let mut stream = renderer.stream_markdown_agent();
    let mut output = Vec::new();

    stream.write_delta(&mut output, "# Memory\n\n").unwrap();
    stream
        .write_delta(&mut output, "| 排名 | 进程 | RSS |\n")
        .unwrap();
    let first = String::from_utf8(output.clone()).unwrap();
    assert!(first.contains("│ Memory"), "{first}");
    assert!(!first.contains("│ | 排名"), "{first}");
    assert!(!first.contains("│ +"), "{first}");

    stream
        .write_delta(
            &mut output,
            "| --- | --- | --- |\n| 1 | ps aux \\| grep cosh | ~42 MB |\n\nDone.",
        )
        .unwrap();
    stream.finish(&mut output, None).unwrap();
    let text = String::from_utf8(output).unwrap();

    assert!(text.contains("│ ┌ table"), "{text}");
    assert!(text.contains("│ │排名"), "{text}");
    assert!(text.contains("ps aux | grep cosh"), "{text}");
    assert!(text.contains("│ Done."), "{text}");
    assert!(!text.contains("| --- | --- | --- |"), "{text}");
}

#[test]
fn markdown_stream_buffers_single_hyphen_table_after_prose_until_body() {
    // "- | -" starts like a list item, but it is the table delimiter:
    // flushing there would emit a header-only table and leave the body
    // row as raw text. With prose before the table it must stay buffered
    // until the body arrives, like a "--- | ---" delimiter does.
    let renderer = RatatuiInlineRenderer::with_width(90);
    let mut stream = renderer.stream_markdown_agent();
    let mut output = Vec::new();

    stream
        .write_delta(&mut output, "Intro text\nCommand | Result\n- | -\n")
        .unwrap();
    let first = String::from_utf8(output.clone()).unwrap();
    assert!(!first.contains("Command"), "{first}");

    stream
        .write_delta(&mut output, "git status | clean\n- run a | b first")
        .unwrap();
    stream.finish(&mut output, None).unwrap();
    let text = String::from_utf8(output).unwrap();

    assert!(text.contains("Intro text"), "{text}");
    assert!(text.contains("\u{250c} table"), "{text}");
    assert!(text.contains("git status"), "{text}");
    assert!(text.contains("clean"), "{text}");
    assert!(!text.contains("- | -"), "{text}");
    assert!(!text.contains("git status | clean"), "{text}");
    assert!(text.contains("\u{2022} run a | b first"), "{text}");
}

#[test]
fn markdown_stream_releases_pipe_output_when_separator_is_missing() {
    let renderer = RatatuiInlineRenderer::with_width(90);
    let mut stream = renderer.stream_markdown_agent();
    let mut output = Vec::new();

    stream
        .write_delta(
            &mut output,
            "Shell output:\n\n| 1 | Virtualization.VirtualMachine | ~1470 MB |\n",
        )
        .unwrap();
    let first = String::from_utf8(output.clone()).unwrap();
    assert!(first.contains("│ Shell output:"), "{first}");
    assert!(!first.contains("Virtualization.VirtualMachine"), "{first}");

    stream
        .write_delta(&mut output, "| 2 | Node | ~572 MB |\n\nDone.")
        .unwrap();
    stream.finish(&mut output, None).unwrap();
    let text = String::from_utf8(output).unwrap();

    assert!(
        text.contains("│ | 1 | Virtualization.VirtualMachine | ~1470 MB |"),
        "{text}"
    );
    assert!(text.contains("│ | 2 | Node | ~572 MB |"), "{text}");
    assert!(text.contains("│ Done."), "{text}");
    assert!(!text.contains("│ ┌ table"), "{text}");
}

#[test]
fn markdown_text_renders_headings_and_block_quotes() {
    let lines = RatatuiInlineRenderer::with_width(34)
        .markdown_text_lines("### 诊断\n> **注意**: `ls ccc` 没有匹配项");

    assert!(lines.iter().any(|line| line == "诊断"));
    assert!(lines.iter().any(|line| line.starts_with("─")));
    assert!(lines
        .iter()
        .any(|line| line.contains("│ 注意: ls ccc 没有匹配项")));
    assert!(!lines.iter().any(|line| line.starts_with("> 注意")));
    assert!(!lines.iter().any(|line| line.contains("###")));
    assert!(!lines.iter().any(|line| line.contains("**")));
}

#[test]
fn markdown_text_prefers_word_boundaries_when_wrapping() {
    let lines = RatatuiInlineRenderer::with_width(42)
        .markdown_text_lines("The workspace command should not split ordinary words.");

    assert!(!lines.iter().any(|line| line.ends_with("wo")));
    assert!(!lines.iter().any(|line| line.starts_with("rkspace")));
}

#[test]
fn markdown_text_strips_simple_inline_markers() {
    let lines = RatatuiInlineRenderer::with_width(60).markdown_text_lines("**原因**: `ccc` 不存在");

    assert!(lines.iter().any(|line| line.contains("原因: ccc 不存在")));
    assert!(!lines.iter().any(|line| line.contains("**")));
    assert!(!lines.iter().any(|line| line.contains('`')));
}

#[test]
fn markdown_render_model_projects_plain_rich_and_styled_outputs() {
    let model = MarkdownRenderModel::parse("**原因**: `ccc` 不存在", 60);

    let rich = model.rich_text_lines().join("\n");
    let plain = model.plain_text_lines().join("\n");
    let styled = model.styled_lines();

    assert!(rich.contains("原因: ccc 不存在"), "{rich}");
    assert!(plain.contains("原因: ccc 不存在"), "{plain}");
    assert!(!rich.contains("**"), "{rich}");
    assert!(!plain.contains('`'), "{plain}");
    assert_eq!(styled.len(), 1, "{styled:?}");

    let spans = &styled[0].spans;
    assert_eq!(spans[0].content.as_ref(), "原因");
    assert!(spans[0].style.add_modifier.contains(Modifier::BOLD));
    assert_eq!(spans[2].content.as_ref(), "ccc");
    assert_eq!(spans[2].style.fg, Some(Color::Yellow));
    assert!(spans[2].style.add_modifier.contains(Modifier::REVERSED));
}

#[test]
fn markdown_agent_response_styles_inline_bold_and_code_for_terminal_output() {
    let renderer = RatatuiInlineRenderer {
        column_limit: None,
        row_limit: None,
        width: 80,
        plain: false,
        styled: true,
        language: crate::Language::EnUs,
    };
    let mut output = Vec::new();

    renderer
        .write_agent_response(&mut output, "**原因**: `ccc` 不存在", None)
        .expect("render styled markdown");

    let text = String::from_utf8(output).expect("utf8 output");
    let clean = strip_ansi_escape(&text);
    assert!(clean.contains("原因: ccc 不存在"), "{clean}");
    assert!(!clean.contains("**"), "{clean}");
    assert!(!clean.contains('`'), "{clean}");
    assert!(text.contains("\x1b[0;1m原因"), "{text:?}");
    assert!(text.contains("\x1b[0;7;33mccc"), "{text:?}");
}

#[test]
fn markdown_agent_response_uses_zh_catalog_title() {
    let renderer = RatatuiInlineRenderer::with_width(80).with_language(crate::Language::ZhCn);
    let mut output = Vec::new();

    renderer
        .write_agent_response(&mut output, "你好，已收到。", None)
        .expect("render zh markdown response");

    let text = String::from_utf8(output).expect("utf8 output");
    assert!(text.contains("╭ Agent 回复"), "{text}");
    assert!(!text.contains("╭ Agent ─"), "{text}");
}

#[test]
fn markdown_agent_response_keeps_styled_cjk_list_card_aligned() {
    let renderer = RatatuiInlineRenderer {
        column_limit: None,
        row_limit: None,
        width: 118,
        plain: false,
        styled: true,
        language: crate::Language::EnUs,
    };
    let mut output = Vec::new();

    renderer
        .write_agent_response(
            &mut output,
            "看起来你输入的是随意的文字，没有明确的指令。\n\
             没关系！\n\
             你可以告诉我你想做什么，比如：\n\n\
             - \"查看当前目录有什么文件\" - 我会推荐 `ls` 相关命令\n\
             - \"查找某个文件\" - 我会推荐 `find` 或 `fd` 命令\n\
             - \"看看 git 最近的提交\" - 我会推荐 `git log` 命令\n\
             - \"这个项目是做什么的\" - 我可以帮你浏览项目结构\n\n\
             请用自然语言描述你想完成的任务，我来帮你找到合适的命令。",
            None,
        )
        .expect("render styled markdown list");

    let text = String::from_utf8(output).expect("utf8 output");
    let clean = strip_ansi_escape(&text);
    assert!(
        clean.contains("• \"查看当前目录有什么文件\" - 我会推荐 ls 相关命令"),
        "{clean}"
    );
    assert!(
        clean.contains("• \"查找某个文件\" - 我会推荐 find 或 fd 命令"),
        "{clean}"
    );
    assert!(
        clean.contains("• \"看看 git 最近的提交\" - 我会推荐 git log 命令"),
        "{clean}"
    );
    assert!(text.contains("\x1b[0;7;33mls"), "{text:?}");
    assert!(text.contains("\x1b[0;7;33mfind"), "{text:?}");
    assert!(text.contains("\x1b[0;7;33mgit log"), "{text:?}");
    assert_rendered_width(&clean, 118);
    assert!(assert_box_lines_same_width(&clean) <= 118, "{clean}");
}

#[test]
fn markdown_agent_response_keeps_styled_inline_code_and_table_borders_aligned() {
    let renderer = RatatuiInlineRenderer {
        column_limit: None,
        row_limit: None,
        width: 96,
        plain: false,
        styled: true,
        language: crate::Language::EnUs,
    };
    let mut output = Vec::new();

    renderer
        .write_agent_response(
            &mut output,
            "我和普通终端的主要区别：`ls`、`find`、`git log` 会作为建议展示。\n\n\
             | 能力 | 普通终端 | Shell 助手 |\n\
             | --- | --- | --- |\n\
             | 命令执行 | 直接执行，无确认 | 需要你审批后才执行 |\n\
             | 结果分析 | 输出原始文本 | 自动分析输出并给出建议 |\n\n\
             简单说：你告诉我想做什么，我帮你想怎么做、做完帮你看结果。",
            None,
        )
        .expect("render styled markdown table");

    let text = String::from_utf8(output).expect("utf8 output");
    let clean = strip_ansi_escape(&text);
    assert!(clean.contains("│ ┌ table"), "{clean}");
    assert!(clean.contains("普通终端"), "{clean}");
    assert!(clean.contains("Shell 助手"), "{clean}");
    assert!(clean.contains("需要你审批后才执行"), "{clean}");
    assert!(text.contains("\x1b[0;7;33mls"), "{text:?}");
    assert_rendered_width(&clean, 96);
    assert!(assert_box_lines_same_width(&clean) <= 96, "{clean}");
}

#[test]
fn markdown_stream_styles_inline_bold_and_code_for_terminal_output() {
    let renderer = RatatuiInlineRenderer {
        column_limit: None,
        row_limit: None,
        width: 90,
        plain: false,
        styled: true,
        language: crate::Language::EnUs,
    };
    let mut stream = renderer.stream_markdown_agent();
    let mut output = Vec::new();

    stream
        .write_delta(&mut output, "- **Build** with `cargo test`\n\n")
        .expect("write styled stream");
    stream.finish(&mut output, None).expect("finish stream");

    let text = String::from_utf8(output).expect("utf8 output");
    let clean = strip_ansi_escape(&text);
    assert!(clean.contains("• Build with cargo test"), "{clean}");
    assert!(!clean.contains("**"), "{clean}");
    assert!(!clean.contains('`'), "{clean}");
    assert!(text.contains("\x1b[0;1;36m• "), "{text:?}");
    assert!(text.contains("\x1b[0;1mBuild"), "{text:?}");
    assert!(text.contains("\x1b[0;7;33mcargo test"), "{text:?}");
}

#[test]
fn markdown_stream_uses_zh_catalog_title() {
    let renderer = RatatuiInlineRenderer::with_width(80).with_language(crate::Language::ZhCn);
    let mut stream = renderer.stream_markdown_agent();
    let mut output = Vec::new();

    stream
        .write_delta(&mut output, "流式响应第一段。")
        .expect("write stream");
    stream.finish(&mut output, None).expect("finish stream");

    let text = String::from_utf8(output).expect("utf8 output");
    assert!(text.contains("╭ Agent 回复"), "{text}");
    assert!(!text.contains("╭ Agent ─"), "{text}");
}

#[test]
fn markdown_text_preserves_nested_list_indentation() {
    let lines = RatatuiInlineRenderer::with_width(38).markdown_text_lines(
        "- Check memory\n  - Review resident set size and pressure\n  1. Capture top processes with ps\n1. Summarize findings for the user",
    );
    let text = lines.join("\n");

    assert!(text.contains("• Check memory"), "{text}");
    assert!(
        text.contains("  ◦ Review resident set size") || text.contains("  ◦ Review resident set"),
        "{text}"
    );
    assert!(text.contains("  1. Capture top processes"), "{text}");
    assert!(text.contains("1. Summarize findings"), "{text}");
    assert!(
        text.lines()
            .any(|line| line.starts_with("    ") && line.contains("pressure")),
        "{text}"
    );
    assert_rendered_width(&text, 38);
}

#[test]
fn plain_markdown_text_preserves_markdown_list_markers() {
    let lines = RatatuiInlineRenderer::plain_with_width(38).markdown_text_lines(
        "- Check memory\n  - Review resident set size and pressure\n1. Summarize findings",
    );
    let text = lines.join("\n");

    assert!(text.contains("- Check memory"), "{text}");
    assert!(text.contains("  - Review resident set size"), "{text}");
    assert!(text.contains("1. Summarize findings"), "{text}");
    assert!(!text.contains("• Check memory"), "{text}");
    assert_rendered_width(&text, 38);
}

#[test]
fn probe_issue_1751_code_block_content_is_syntax_highlighted() {
    let model = MarkdownRenderModel::parse(
        "```python\ndef greet(name):\n    if name:\n        return name\n```",
        60,
    );

    let styled = model.styled_lines();
    let def_line = styled
        .iter()
        .find(|line| line.spans.iter().any(|span| span.content.contains("def")))
        .expect("code block line with def");
    assert!(
        def_line.spans.iter().any(|span| span.style.fg.is_some()),
        "code block content should carry syntax-highlight colors: {def_line:?}"
    );
}

#[test]
fn markdown_styled_code_block_colors_keywords_strings_and_calls() {
    let model =
        MarkdownRenderModel::parse("```python\ndef greet(name):\n    return f(\"hi\")\n```", 60);

    let styled = model.styled_lines();
    let all_spans = styled
        .iter()
        .flat_map(|line| line.spans.iter())
        .collect::<Vec<_>>();

    let keyword = all_spans
        .iter()
        .find(|span| span.content.as_ref() == "def")
        .expect("keyword span");
    assert_eq!(keyword.style.fg, Some(Color::Cyan));
    assert!(keyword.style.add_modifier.contains(Modifier::BOLD));

    let string_lit = all_spans
        .iter()
        .find(|span| span.content.as_ref() == "\"hi\"")
        .expect("string span");
    assert_eq!(string_lit.style.fg, Some(Color::Green));

    let call = all_spans
        .iter()
        .find(|span| span.content.as_ref() == "f")
        .expect("call span");
    assert_eq!(call.style.fg, Some(Color::Yellow));
}

#[test]
fn markdown_styled_code_block_colors_bash_comments() {
    let model = MarkdownRenderModel::parse("```bash\necho ok # note\n```", 60);

    let styled = model.styled_lines();
    let comment = styled
        .iter()
        .flat_map(|line| line.spans.iter())
        .find(|span| span.content.contains("# note"))
        .expect("comment span");
    assert_eq!(comment.style.fg, Some(Color::DarkGray));
}

#[test]
fn markdown_styled_code_block_leaves_unknown_language_unstyled() {
    let model = MarkdownRenderModel::parse("```brainfuck\n+++ if def\n```", 60);

    let styled = model.styled_lines();
    let content = styled
        .iter()
        .flat_map(|line| line.spans.iter())
        .find(|span| span.content.contains("+++ if def"))
        .expect("content span");
    assert_eq!(content.style.fg, None, "{content:?}");
}

#[test]
fn markdown_styled_code_block_keeps_border_geometry_aligned() {
    let model = MarkdownRenderModel::parse(
        "```python\ndef greet(name):\n    if name:\n        return name\n```",
        60,
    );

    let text = model
        .styled_lines()
        .iter()
        .map(crate::ui::agent_render::line_to_string)
        .collect::<Vec<_>>()
        .join("\n");
    assert_box_lines_aligned(&text, 60);
    assert!(text.contains("┌ code: python "), "{text}");
    assert!(
        text.lines().last().is_some_and(|l| l.starts_with('└')),
        "{text}"
    );
}

#[test]
fn markdown_agent_response_emits_ansi_colors_inside_code_block() {
    let renderer = RatatuiInlineRenderer {
        column_limit: None,
        row_limit: None,
        width: 80,
        plain: false,
        styled: true,
        language: crate::Language::EnUs,
    };
    let mut output = Vec::new();

    renderer
        .write_agent_response(
            &mut output,
            "```python\ndef greet(name):\n    return name\n```",
            None,
        )
        .expect("render styled code block");

    let text = String::from_utf8(output).expect("utf8 output");
    let clean = strip_ansi_escape(&text);
    assert!(clean.contains("def greet(name):"), "{clean}");
    assert!(text.contains("\x1b[0;1;36mdef"), "{text:?}");
}

#[test]
fn markdown_plain_code_block_stays_free_of_ansi_styles() {
    let plain = RatatuiInlineRenderer::plain_with_width(60)
        .markdown_text_lines("```python\ndef greet(name):\n    return name\n```")
        .join("\n");

    assert!(!plain.contains('\x1b'), "{plain:?}");
    assert!(plain.contains("def greet(name):"), "{plain}");
}

#[test]
fn markdown_styled_code_block_keeps_cpp_only_keywords_plain_in_c() {
    // C++-only identifiers must not color inside a `c` fence; the same
    // tokens do color inside a `cpp` fence.
    let c_model = MarkdownRenderModel::parse("```c\nclass namespace int x;\n```", 60);
    let c_spans = c_model
        .styled_lines()
        .iter()
        .flat_map(|line| {
            line.spans
                .iter()
                .map(|s| (s.content.to_string(), s.style.fg))
        })
        .collect::<Vec<_>>();
    assert!(c_spans
        .iter()
        .any(|(text, fg)| text == "int" && *fg == Some(Color::Cyan)));
    assert!(!c_spans
        .iter()
        .any(|(text, fg)| text == "class" && fg.is_some()));

    let cpp_model = MarkdownRenderModel::parse("```cpp\nclass Foo {};\n```", 60);
    let cpp_styled = cpp_model.styled_lines();
    let cpp_keyword = cpp_styled
        .iter()
        .flat_map(|line| line.spans.iter())
        .find(|span| span.content.as_ref() == "class")
        .expect("cpp class keyword span");
    assert_eq!(cpp_keyword.style.fg, Some(Color::Cyan));
}

#[test]
fn markdown_styled_code_block_tokenizes_line_by_line_only() {
    // The highlighter is intentionally line-based: a python triple-quoted
    // string colors the quote lines but continuation lines fall back to
    // plain text instead of leaking string color.
    let model =
        MarkdownRenderModel::parse("```python\ndoc = \"\"\"start\nmiddle line\n\"\"\"\n```", 60);

    let styled = model.styled_lines();
    let middle = styled
        .iter()
        .find(|line| crate::ui::agent_render::line_to_string(line).contains("middle line"))
        .expect("continuation line");
    assert!(
        middle
            .spans
            .iter()
            .filter(|span| !span.content.contains('\u{2502}'))
            .all(|span| span.style.fg.is_none()),
        "{middle:?}"
    );
}

#[test]
fn markdown_styled_code_block_truncates_over_long_language_label() {
    // An info string longer than the panel must not produce an over-wide
    // styled Line: the outer Paragraph would re-wrap it and break the
    // inner borders.
    let renderer = RatatuiInlineRenderer {
        column_limit: None,
        row_limit: None,
        width: 40,
        plain: false,
        styled: true,
        language: crate::Language::EnUs,
    };
    let mut output = Vec::new();

    renderer
        .write_agent_response(
            &mut output,
            "```this-language-label-is-longer-than-the-panel\nx\n```",
            None,
        )
        .expect("render styled code block");

    let text = String::from_utf8(output).expect("utf8 output");
    let clean = strip_ansi_escape(&text);
    assert_rendered_width(&clean, 40);
    assert!(clean.contains("┌ code: this-language"), "{clean}");
    assert!(clean.contains("…"), "{clean}");
    // Border rows stay intact: title row ends with the corner, and the
    // code row keeps both inner border glyphs on one line.
    assert!(
        clean.lines().any(|l| l.contains('┌') && l.contains('┐')),
        "{clean}"
    );
    assert!(
        clean
            .lines()
            .any(|l| l.contains("│ x") && l.matches('│').count() >= 2),
        "{clean}"
    );
}

#[test]
fn markdown_body_evidence_survives_panel_finish_and_ignores_unwritten_text() {
    struct FailedWriter;
    impl std::io::Write for FailedWriter {
        fn write(&mut self, _: &[u8]) -> std::io::Result<usize> {
            Err(std::io::Error::other("display failed"))
        }
        fn flush(&mut self) -> std::io::Result<()> {
            Ok(())
        }
    }
    for renderer in [
        RatatuiInlineRenderer::with_width(60),
        RatatuiInlineRenderer::plain_with_width(60),
    ] {
        let mut stream = renderer.stream_markdown_agent();
        stream.write_delta(&mut Vec::new(), "answer body").unwrap();
        assert!(
            !stream.has_rendered_body(),
            "only buffered bytes are not visible body"
        );
        stream.finish(&mut Vec::new(), None).unwrap();
        assert!(
            stream.has_rendered_body(),
            "successful rendered body must remain known after panel close"
        );
        assert!(!stream.has_started());
        let mut blank = renderer.stream_markdown_agent();
        blank.write_delta(&mut Vec::new(), " \n\t\x1b[0m").unwrap();
        blank.finish(&mut Vec::new(), None).unwrap();
        assert!(!blank.has_rendered_body());
        let mut failed = renderer.stream_markdown_agent();
        failed
            .write_delta(&mut Vec::new(), "unwritten answer")
            .unwrap();
        assert!(failed.finish(&mut FailedWriter, None).is_err());
        assert!(!failed.has_rendered_body());
    }
}

#[test]
fn markdown_stream_reports_truncated_oversized_styled_line() {
    for (language, notice) in [
        (crate::Language::EnUs, "Response truncated"),
        (crate::Language::ZhCn, "回答已截断"),
    ] {
        let mut renderer = RatatuiInlineRenderer::with_width(100).with_language(language);
        renderer.styled = true;
        let content_width = renderer.content_width();
        let mut stream = renderer.stream_markdown_agent();
        let mut output = Vec::new();
        let response = format!("{}BIGTAIL", "A".repeat(1_000_000));

        stream.write_delta(&mut output, &response).unwrap();
        assert!(stream.finish(&mut output, None).unwrap());
        let text = strip_ansi_escape(&String::from_utf8(output).unwrap());

        assert!(
            text.contains(notice),
            "missing truncation notice for {language:?}"
        );
        assert!(!text.contains("BIGTAIL"));
        assert!(text.contains(&"A".repeat(content_width)));
        assert_eq!(text.matches(notice).count(), 1);
    }
}

#[test]
fn markdown_stream_preserves_shorter_styled_fragments_after_word_wrap() {
    let mut renderer = RatatuiInlineRenderer::with_width(100);
    renderer.styled = true;
    let word_len = renderer.content_width() + 3;
    let chunk = format!("{}\n", "B".repeat(word_len));
    let mut stream = renderer.stream_markdown_agent();
    let mut output = Vec::new();
    for _ in 0..100 {
        stream.write_delta(&mut output, &chunk).unwrap();
    }
    stream.write_delta(&mut output, "MANYTAIL").unwrap();
    assert!(stream.finish(&mut output, None).unwrap());

    let text = strip_ansi_escape(&String::from_utf8(output).unwrap());
    assert_eq!(text.matches('B').count(), word_len * 100);
    assert!(text.contains("MANYTAIL"));
    assert!(!text.contains("Response truncated"));
}

#[test]
fn markdown_stream_starts_on_a_fresh_line_after_unterminated_tool_output() {
    let mut styled = RatatuiInlineRenderer::with_width(80);
    styled.styled = true;
    for renderer in [
        RatatuiInlineRenderer::plain_with_width(80),
        RatatuiInlineRenderer::with_width(80),
        styled,
    ] {
        let mut output = b"tool-output".to_vec();
        let mut stream = renderer.stream_markdown_agent();
        stream.write_delta(&mut output, "answer\n\n").unwrap();
        stream.finish(&mut output, None).unwrap();
        let text = String::from_utf8(output).unwrap();
        assert!(text.starts_with("tool-output\n"), "{text:?}");
        assert!(text.contains("answer"), "{text:?}");
    }
}

#[test]
fn markdown_code_fence_ignores_info_string_and_closes_on_longer_fence() {
    let nested = "```markdown\n```rust\nlet x = 1;\n````\n\nafter paragraph";
    let rendered = RatatuiInlineRenderer::plain_with_width(80)
        .markdown_text_lines(nested)
        .join("\n");
    assert!(rendered.contains("```rust"), "{rendered}");
    assert!(rendered.contains("let x = 1;"), "{rendered}");
    assert!(rendered.contains("after paragraph"), "{rendered}");
    assert!(!rendered.contains("````"), "{rendered}");
}

#[test]
fn markdown_inline_code_preserves_literal_emphasis_markers() {
    let model = MarkdownRenderModel::parse("Call `__init__` with `**kwargs` or use `2 ** 3`.", 80);
    let expected = "Call __init__ with **kwargs or use 2 ** 3.";

    assert_eq!(model.plain_text_lines(), [expected]);
    assert_eq!(model.rich_text_lines(), [expected]);
}

#[test]
fn markdown_stream_does_not_flush_early_on_nested_info_string_fence() {
    let renderer = RatatuiInlineRenderer::plain_with_width(80);
    let mut stream = renderer.stream_markdown_agent();
    let mut output = Vec::new();
    stream
        .write_delta(&mut output, "```markdown\n```rust\n\nstill inside\n")
        .unwrap();
    assert!(
        output.is_empty(),
        "nested info-string fence must not close outer fence: {:?}",
        String::from_utf8_lossy(&output)
    );
    stream.write_delta(&mut output, "````\n\noutside").unwrap();
    stream.finish(&mut output, None).unwrap();
    let text = String::from_utf8(output).unwrap();
    assert!(text.contains("```rust"), "{text}");
    assert!(text.contains("still inside"), "{text}");
    assert!(text.contains("outside"), "{text}");
}

#[test]
fn markdown_code_fence_ignores_four_space_indented_closing_fence() {
    let markdown = "```markdown\n    ````\nstill code\n```\n\nafter paragraph";
    let lines = RatatuiInlineRenderer::with_width(60).markdown_text_lines(markdown);
    let text = lines.join("\n");
    assert!(text.contains("│     ````"), "{text}");
    assert!(text.contains("│ still code"), "{text}");
    assert!(
        lines.last().map(String::as_str) == Some("after paragraph"),
        "{text}"
    );
    assert_eq!(text.matches("┌ code:").count(), 1, "{text}");
}

#[test]
fn markdown_stream_does_not_flush_early_on_indented_closing_fence() {
    let renderer = RatatuiInlineRenderer::plain_with_width(80);
    let mut stream = renderer.stream_markdown_agent();
    let mut output = Vec::new();
    stream
        .write_delta(&mut output, "```markdown\n    ````\n\nstill inside\n")
        .unwrap();
    assert!(
        output.is_empty(),
        "4-space indented fence must not close outer fence: {:?}",
        String::from_utf8_lossy(&output)
    );
    stream.write_delta(&mut output, "```\n\noutside").unwrap();
    stream.finish(&mut output, None).unwrap();
    let text = String::from_utf8(output).unwrap();
    assert!(text.contains("    ````"), "{text}");
    assert!(text.contains("still inside"), "{text}");
    assert!(text.contains("outside"), "{text}");
}

#[test]
fn markdown_stream_does_not_split_inside_completed_fence_in_single_delta() {
    let renderer = RatatuiInlineRenderer::with_width(60);
    let mut stream = renderer.stream_markdown_agent();
    let mut output = Vec::new();

    stream
        .write_delta(
            &mut output,
            "```markdown\n```rust\n\nstill inside\n````\nafter",
        )
        .unwrap();
    assert!(
        output.is_empty(),
        "blank line inside completed fence must not split stream: {:?}",
        String::from_utf8_lossy(&output)
    );

    stream.finish(&mut output, None).unwrap();
    let text = String::from_utf8(output).unwrap();
    assert_eq!(text.matches("│ ┌ code:").count(), 1, "{text}");
    assert!(text.contains("│ │ ```rust"), "{text}");
    assert!(text.contains("│ │ still inside"), "{text}");
    assert!(text.contains("│ after"), "{text}");
    assert!(!text.contains("│ │ after"), "{text}");
    let code_end = text.find("│ └").expect("closing code block border");
    let after_pos = text.find("│ after").expect("outside trailing paragraph");
    assert!(after_pos > code_end, "{text}");
}

#[test]
fn markdown_stream_flushes_blank_line_after_completed_fence_in_single_delta() {
    let renderer = RatatuiInlineRenderer::with_width(60);
    let mut stream = renderer.stream_markdown_agent();
    let mut output = Vec::new();

    stream
        .write_delta(
            &mut output,
            "```markdown\n```rust\n\nstill inside\n````\n\nafter",
        )
        .unwrap();
    let flushed = String::from_utf8(output.clone()).unwrap();
    assert_eq!(flushed.matches("│ ┌ code:").count(), 1, "{flushed}");
    assert!(flushed.contains("│ │ ```rust"), "{flushed}");
    assert!(flushed.contains("│ │ still inside"), "{flushed}");
    assert!(!flushed.contains("after"), "{flushed}");

    stream.finish(&mut output, None).unwrap();
    let text = String::from_utf8(output).unwrap();
    assert_eq!(text.matches("│ ┌ code:").count(), 1, "{text}");
    assert!(text.contains("│ after"), "{text}");
    assert!(!text.contains("│ │ after"), "{text}");
}

#[test]
fn markdown_stream_keeps_nested_list_indentation() {
    let cases = [
        (
            "1. Check disk\n    - run df\n    - run du\n2. Clean up\n- top\n  - child\n",
            vec![
                "1. Check disk",
                "    ◦ run df",
                "    ◦ run du",
                "2. Clean up",
                "• top",
                "  ◦ child",
            ],
        ),
        (
            "1. Check disk\n\n    - run df\n\n2. Clean up\n",
            vec!["1. Check disk", "    ◦ run df", "2. Clean up"],
        ),
    ];
    for (markdown, expected) in cases {
        let mut renderer = RatatuiInlineRenderer::with_width(60);
        let mut rows = renderer.markdown_text_lines(markdown);
        rows.retain(|row| !row.is_empty());
        assert_eq!(rows, expected);

        renderer.styled = true;
        let mut stream = renderer.stream_markdown_agent();
        let mut output = Vec::new();
        for line in markdown.split_inclusive('\n') {
            stream.write_delta(&mut output, line).unwrap();
        }
        stream.finish(&mut output, None).unwrap();
        let text = strip_ansi_escape(&String::from_utf8(output).unwrap());
        let rows = text
            .lines()
            .filter_map(|line| line.strip_prefix("│ ")?.strip_suffix('│'))
            .map(str::trim_end)
            .filter(|row| !row.is_empty())
            .collect::<Vec<_>>();
        assert_eq!(rows, expected);
    }
}

#[test]
fn markdown_closes_code_fence_indented_inside_a_list_item() {
    let cases = [
        ("four spaces", "1. a\n\n    ```sh\n    ls\n    ```\n\n2. b", 1),
        ("tab", "1. a\n\n\t```sh\n\tls\n\t```\n\n2. b", 1),
        ("tab stop", "1. a\n\n    ```sh\n    ls\n  \t```\n\n2. b", 1),
        (
            "nested list",
            "1. a\n   - c\n\n     ```sh\n     ls\n     ```\n\n2. b",
            1,
        ),
        (
            "closer further left",
            "1. a\n\n    ```sh\n    ls\n  ```\n\n2. b",
            1,
        ),
        (
            "closer three columns deeper",
            "1. a\n\n    ```sh\n    ls\n       ```\n\n2. b",
            1,
        ),
        // Four columns deeper than the opening fence is still code.
        (
            "fence inside the code",
            "1. a\n\n    ```sh\n        ```\n    ls\n    ```\n\n2. b",
            2,
        ),
    ];
    for (name, markdown, code_rows) in cases {
        let renderer = RatatuiInlineRenderer::plain_with_width(60);
        let from_code = |text: &str| {
            text.lines()
                .map(str::trim)
                .skip_while(|line| *line != "+-- code: sh")
                .filter(|line| !line.is_empty())
                .map(str::to_string)
                .collect::<Vec<_>>()
        };
        let rendered = from_code(&renderer.markdown_text_lines(markdown).join("\n"));
        assert_eq!(rendered.len(), code_rows + 3, "{name}: {rendered:?}");
        assert!(rendered[code_rows].ends_with("ls"), "{name}: {rendered:?}");
        assert_eq!(rendered[code_rows + 1..], ["+--", "2. b"], "{name}");

        let mut stream = renderer.stream_markdown_agent();
        let mut output = Vec::new();
        for ch in markdown.chars() {
            stream.write_delta(&mut output, &ch.to_string()).unwrap();
        }
        stream.finish(&mut output, None).unwrap();
        let streamed = from_code(&String::from_utf8(output).unwrap());
        assert_eq!(streamed, rendered, "{name}: streamed and static output");
    }
}
