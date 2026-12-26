use super::*;

pub(super) fn tabular_input(delimiter: char) -> String {
    format!(
        "id{delimiter}message\r\n{}",
        (0..100)
            .map(|i| format!("{i}{delimiter}record-{i}-{}\r\n", "payload ".repeat(12)))
            .collect::<String>()
    )
}

#[test]
fn tabular_pipeline_preserves_all_rows_without_storing_originals() {
    for delimiter in [',', '\t'] {
        let input = tabular_input(delimiter);
        let concrete = Arc::new(CountingStore::default());
        let store: Arc<dyn StashStore> = concrete.clone();
        let run = PostToolPipeline::run(&request(&input), &build_log_config(), Some(&store));
        assert_eq!(run.response.disposition, Disposition::Applied);
        assert_eq!(run.response.content_type, Some(ContentType::Tabular));
        assert_eq!(
            run.response.applied_operations,
            [AppliedOperation::TabularCompaction]
        );
        assert_eq!(run.response.recoverability, Recoverability::Lossless);
        assert_eq!(
            run.response.output,
            input.replace("\r\n", "\n").trim_end_matches('\n')
        );
        assert!(run.response.stash_keys.is_empty());
        assert_eq!(concrete.stash_calls.load(Ordering::Relaxed), 0);
        assert_eq!(concrete.delete_calls.load(Ordering::Relaxed), 0);
    }
}

#[test]
fn tab_padded_markdown_keeps_unicode_edge_cells() {
    for header in [
        "\u{a0}\t|\t\"price\"",
        "\"price\"\t|\t\u{3000}",
        "\u{2009}\t|\t\u{202f}",
        "\u{feff}\t|\t\"price\"",
    ] {
        let mut input = format!("{header}\n---\t|\t---\n");
        for row in 0..48 {
            input.push_str(&format!("\"{row:03}\"\t|\t\"value {row}\"\n"));
        }
        let run = PostToolPipeline::run(&request(&input), &build_log_config(), None);
        assert_eq!(
            run.response.disposition,
            Disposition::Passthrough,
            "{header:?}"
        );
        assert_eq!(run.response.output, input);
    }
}

#[test]
fn tab_padded_markdown_keeps_quotes_after_escaped_pipes() {
    let mut input = String::from("|\t\"key\"\t|\tpath\\\\|name\t|\n|\t:---\t|\t---:\t|\n");
    for row in 0..48 {
        input.push_str(&format!("|\t\"{row:03}\"\t|\t\"result {row}\"\t|\n"));
    }
    let run = PostToolPipeline::run(&request(&input), &build_log_config(), None);
    assert_eq!(run.response.content_type, Some(ContentType::Tabular));
    assert_eq!(run.response.disposition, Disposition::Passthrough);
    assert_eq!(run.response.output, input);
}

#[test]
fn tab_padded_markdown_tables_keep_their_literal_cell_quotes() {
    for (header, prefix, bom, line_ending, rows) in [
        ("", "", "", "\n", 64),
        ("", "", "\u{feff}", "\r\n", 64),
        ("", "", "", "\n", 240),
        ("    ", "    ", "", "\n", 64),
        ("\t", "\t", "", "\n", 64),
        ("> ", "> ", "", "\n", 64),
        ("> > ", "> > ", "", "\r\n", 64),
        ("", "", "", "\r", 64),
        ("- ", "  ", "", "\n", 64),
        ("- [ ] ", "  ", "", "\n", 64),
        ("1. [X] ", "   ", "", "\r\n", 64),
        ("+\t", "\t", "", "\n", 64),
        ("12) ", "    ", "", "\r", 64),
        ("> 1. ", ">    ", "", "\r\n", 64),
        ("- > * ", "  >   ", "\u{feff}", "\n", 64),
    ] {
        let mut input = format!(
            "{bom}{header}|\t\"check\"\t|\t\"message\"\t|{line_ending}{prefix}|\t:-------\t|\t-------:\t|{line_ending}"
        );
        for row in 0..rows {
            input.push_str(&format!(
                "{prefix}|\t\"{row:03}\"\t|\t\"result {row}\"\t|{line_ending}"
            ));
        }

        let run = PostToolPipeline::run(&request(&input), &build_log_config(), None);
        assert_eq!(run.response.content_type, Some(ContentType::Tabular));
        assert_eq!(
            run.response.disposition,
            Disposition::Passthrough,
            "{rows} rows with header prefix {header:?} and continuation {prefix:?} and line ending {line_ending:?}"
        );
        assert_eq!(run.response.output, input);
        assert!(run.response.applied_operations.is_empty());
        assert!(run.response.stash_keys.is_empty());
        assert_eq!(run.response.before_tokens, run.response.after_tokens);
    }
}

#[test]
fn tsv_fields_with_literal_pipes_still_compact() {
    let input = format!(
        "\"id\"\t\"status | detail\"\r\n{}",
        (0..64)
            .map(|i| format!("\"{i:03}\"\t\"| ready {i} |\"\r\n"))
            .collect::<String>()
    );
    let expected = input.replace('"', "").replace("\r\n", "\n");
    let run = PostToolPipeline::run(&request(&input), &build_log_config(), None);

    assert_eq!(run.response.disposition, Disposition::Applied);
    assert_eq!(run.response.content_type, Some(ContentType::Tabular));
    assert_eq!(
        run.response.applied_operations,
        [AppliedOperation::TabularCompaction]
    );
    assert_eq!(run.response.output, expected.trim_end_matches('\n'));
}

#[test]
fn rectangular_source_and_prose_never_lose_lines() {
    for origin in [ContentOrigin::CommandOutput, ContentOrigin::ApiResponse] {
        for template in [
            "def function_{index}(a, b): return a + b",
            "assert_equal(expected_value_number_{index}, actual_value_number_{index})",
            "- Note {index}, the parser rejected the header row while processing request {index} in the ingestion pipeline",
        ] {
            let input = (0..100)
                .map(|i| template.replace("{index}", &i.to_string()))
                .collect::<Vec<_>>()
                .join("\n");
            let concrete = Arc::new(CountingStore::default());
            let store: Arc<dyn StashStore> = concrete.clone();
            let mut req = request(&input);
            req.content_origin = origin;
            let run = PostToolPipeline::run(&req, &build_log_config(), Some(&store));
            assert_eq!(run.response.output, input);
            assert!(run.response.applied_operations.is_empty());
            assert!(run.response.stash_keys.is_empty());
            assert_eq!(concrete.stash_calls.load(Ordering::Relaxed), 0);
        }
    }
}

#[test]
fn tabular_dry_run_and_timeout_do_not_leave_originals() {
    for dry_run in [true, false] {
        let input = tabular_input(',');
        let concrete = Arc::new(CountingStore::default());
        let store: Arc<dyn StashStore> = concrete.clone();
        let mut config = build_log_config();
        if dry_run {
            config.compression_enabled = false;
        } else {
            config.timeout = Duration::ZERO;
        }
        let run = PostToolPipeline::run(&request(&input), &config, Some(&store));
        assert_eq!(run.response.output, input);
        assert_eq!(
            run.response.disposition,
            if dry_run {
                Disposition::DryRun
            } else {
                Disposition::Timeout
            }
        );
        assert!(run.response.applied_operations.is_empty());
        assert!(run.response.stash_keys.is_empty());
        assert!(concrete.is_empty());
        assert_eq!(concrete.stash_calls.load(Ordering::Relaxed), 0);
        assert_eq!(concrete.delete_calls.load(Ordering::Relaxed), 0);
        if dry_run {
            assert_eq!(run.operations, [AppliedOperation::TabularCompaction]);
            assert!(run.response.after_tokens < run.response.before_tokens);
        }
    }
}

#[test]
fn tabular_respects_origin_status_and_text_capability() {
    let input = tabular_input(',');
    for mode in 0..4 {
        let mut req = request(&input);
        match mode {
            0 => req.content_origin = ContentOrigin::FileContent,
            1 => req.status = ToolResultStatus::Error,
            2 => req.capabilities.replace_output = false,
            3 => req.capabilities.replace_with_text = false,
            _ => unreachable!(),
        }
        let run = PostToolPipeline::run(&req, &build_log_config(), None);
        assert_eq!(run.response.output, input);
        assert_eq!(run.response.disposition, Disposition::Passthrough);
        assert!(run.operations.is_empty());
    }
}

#[test]
fn tabular_full_candidate_needs_no_recovery_and_small_input_has_no_savings() {
    let input = "\"a\",\"b\"\r\n\"x\",\"y\"\r\n\"z\",\"w\"\r\n";
    let mut req = request(input);
    req.capabilities.recovery = tokenless_protocol::RecoveryMethod::None;
    let run = PostToolPipeline::run(&req, &build_log_config(), None);
    assert_eq!(
        run.response.applied_operations,
        [AppliedOperation::TabularCompaction]
    );
    assert_eq!(run.response.recoverability, Recoverability::Lossless);
    assert!(run.response.stash_keys.is_empty());
    req.content = "a,b\nx,y\nz,w".into();
    let run = PostToolPipeline::run(&req, &build_log_config(), None);
    assert_eq!(run.response.disposition, Disposition::NoSavings);
    assert_eq!(run.response.output, req.content);
}
