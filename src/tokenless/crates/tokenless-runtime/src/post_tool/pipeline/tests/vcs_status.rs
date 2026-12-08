use super::*;

fn vcs_status_input() -> String {
    "\
On branch feat/vcs-status
Your branch is ahead of 'origin/main' by 1 commit.
  (use \"git push\" to publish your local commits)

Changes not staged for commit:
  (use \"git add <file>...\" to update what will be committed)
  (use \"git restore <file>...\" to discard changes in working directory)
\tmodified:   crates/tokenless-runtime/src/entry.rs
\tmodified:   crates/tokenless-runtime/src/lib.rs
\tmodified:   crates/tokenless-runtime/src/tests.rs

no changes added to commit (use \"git add\" and/or \"git commit -a\")
"
    .to_owned()
}

fn colored_vcs_status_input() -> String {
    "\
On branch feat/vcs-status
Your branch is ahead of 'origin/main' by 1 commit.
  (use \"git push\" to publish your local commits)

Changes to be committed:
  (use \"git restore --staged <file>...\" to unstage)
\t\x1b[32mmodified:   crates/tokenless-runtime/src/entry.rs\x1b[m
\t\x1b[32mmodified:   crates/tokenless-runtime/src/lib.rs\x1b[m
\t\x1b[32mmodified:   crates/tokenless-runtime/src/tests.rs\x1b[m
"
    .to_owned()
}

#[test]
fn vcs_status_applies_losslessly_on_command_output_even_without_recovery_or_stash() {
    let input = vcs_status_input();
    let concrete = Arc::new(CountingStore::default());
    let store: Arc<dyn StashStore> = concrete.clone();

    for (recovery, attach_store) in [
        (tokenless_protocol::RecoveryMethod::None, false),
        (tokenless_protocol::RecoveryMethod::None, true),
        (tokenless_protocol::RecoveryMethod::Shell, true),
    ] {
        let mut req = request(&input);
        req.content_origin = ContentOrigin::CommandOutput;
        req.capabilities.recovery = recovery;
        let mut cfg = build_log_config();
        cfg.vcs_status_enabled = true;
        cfg.require_reversibility = true;
        let run = PostToolPipeline::run(&req, &cfg, attach_store.then_some(&store));

        assert_eq!(run.response.disposition, Disposition::Applied);
        assert_eq!(run.response.content_type, Some(ContentType::VcsStatus));
        assert_eq!(
            run.response.applied_operations,
            [AppliedOperation::VcsStatusReduction]
        );
        assert_eq!(run.response.recoverability, Recoverability::Lossless);
        assert!(run.response.stash_keys.is_empty());
        assert_eq!(concrete.stash_calls.load(Ordering::Relaxed), 0);
        assert!(
            run.response
                .output
                .contains("M crates/tokenless-runtime/src/{entry.rs,lib.rs,tests.rs}")
        );
    }
}

#[test]
fn colored_vcs_status_reports_terminal_cleanup_and_reduction() {
    let input = colored_vcs_status_input();
    let mut req = request(&input);
    req.content_origin = ContentOrigin::CommandOutput;
    req.capabilities.recovery = tokenless_protocol::RecoveryMethod::None;
    let mut cfg = build_log_config();
    cfg.vcs_status_enabled = true;

    let run = PostToolPipeline::run(&req, &cfg, None);
    assert_eq!(run.response.disposition, Disposition::Applied);
    assert_eq!(run.response.content_type, Some(ContentType::VcsStatus));
    assert_eq!(
        run.response.applied_operations,
        [
            AppliedOperation::TerminalCleanup,
            AppliedOperation::VcsStatusReduction,
        ]
    );
    assert_eq!(run.response.recoverability, Recoverability::Lossless);
    assert!(!run.response.output.contains('\x1b'));
}

#[test]
fn vcs_status_respects_origin_error_search_capability_and_size_gates() {
    let input = vcs_status_input();
    for mode in 0..9 {
        let mut req = request(&input);
        req.content_origin = ContentOrigin::CommandOutput;
        let mut cfg = build_log_config();
        cfg.vcs_status_enabled = true;
        match mode {
            0 => cfg.vcs_status_enabled = false,
            1 => req.content_origin = ContentOrigin::FileRead,
            2 => req.content_origin = ContentOrigin::FileContent,
            3 => req.content_origin = ContentOrigin::ApiResponse,
            4 => {
                req.status = ToolResultStatus::Error;
                req.exit_code = Some(1);
            }
            5 => req.tool_name = "Grep".into(),
            6 => req.capabilities.replace_output = false,
            7 => req.capabilities.replace_with_text = false,
            8 => cfg.max_input_bytes = input.len() - 1,
            _ => unreachable!(),
        }
        let run = PostToolPipeline::run(&req, &cfg, None);
        let expected_disposition = if mode == 5 {
            Disposition::NoSavings
        } else {
            Disposition::Passthrough
        };
        assert_eq!(
            run.response.disposition, expected_disposition,
            "mode {mode}"
        );
        assert_eq!(run.response.output, input, "mode {mode}");
        assert!(run.response.applied_operations.is_empty(), "mode {mode}");
        assert!(run.response.stash_keys.is_empty(), "mode {mode}");
    }
}

#[test]
fn vcs_status_kill_switch_emits_no_new_wire_values() {
    let input = vcs_status_input();
    let mut req = request(&input);
    req.content_origin = ContentOrigin::CommandOutput;
    let mut cfg = build_log_config();
    cfg.vcs_status_enabled = false;

    let run = PostToolPipeline::run(&req, &cfg, None);
    assert_eq!(run.response.disposition, Disposition::Passthrough);
    assert_eq!(run.response.content_type, Some(ContentType::PlainText));
    assert!(run.response.applied_operations.is_empty());
    assert_eq!(run.response.output, input);
}

#[test]
fn vcs_status_dry_run_preserves_original_and_predicts_savings() {
    let input = vcs_status_input();
    let mut req = request(&input);
    req.content_origin = ContentOrigin::CommandOutput;
    let mut cfg = build_log_config();
    cfg.vcs_status_enabled = true;
    cfg.compression_enabled = false;

    let run = PostToolPipeline::run(&req, &cfg, None);
    assert_eq!(run.response.disposition, Disposition::DryRun);
    assert_eq!(run.response.content_type, Some(ContentType::VcsStatus));
    assert_eq!(run.response.output, input);
    assert!(run.response.after_tokens < run.response.before_tokens);
    assert!(run.response.applied_operations.is_empty());
    assert!(run.response.stash_keys.is_empty());
}

#[test]
fn compound_git_status_and_cargo_check_retains_build_log_route_regardless_of_toggle() {
    let mut input = String::from(
        "On branch main\nYour branch is up to date with 'origin/main'.\n\nnothing to commit, working tree clean\n\n",
    );
    for i in 0..30 {
        input.push_str(&format!(
            "   Compiling dep_{i:02} v0.1.0 (/work/deps/dep_{i:02})\n"
        ));
    }
    input.push_str("    Finished `dev` profile [unoptimized + debuginfo] target(s) in 2.15s\n");

    for vcs_status_enabled in [true, false] {
        let store: Arc<dyn StashStore> = Arc::new(CountingStore::default());
        let mut req = request(&input);
        req.content_origin = ContentOrigin::CommandOutput;
        req.capabilities.recovery = tokenless_protocol::RecoveryMethod::Shell;
        let mut cfg = build_log_config();
        cfg.vcs_status_enabled = vcs_status_enabled;
        cfg.min_input_chars = 0;

        let run = PostToolPipeline::run(&req, &cfg, Some(&store));
        assert_eq!(
            run.response.content_type,
            Some(ContentType::BuildLog),
            "vcs_status_enabled={vcs_status_enabled}"
        );
        assert_eq!(
            run.response.disposition,
            Disposition::Applied,
            "vcs_status_enabled={vcs_status_enabled}"
        );
        assert!(
            run.response
                .applied_operations
                .contains(&AppliedOperation::BuildLogReduction),
            "vcs_status_enabled={vcs_status_enabled}: {:?}",
            run.response.applied_operations
        );
    }

    // Same compound guarantee when the status prefix itself exceeds 64 KiB,
    // including tab-indented build lines appended directly to a Staged section.
    let mut huge_compound = String::from(
        "On branch main\nChanges not staged for commit:\n  (use \"git add <file>...\" to update what will be committed)\n",
    );
    for i in 0..1600 {
        huge_compound.push_str(&format!(
            "\tmodified:   packages/service_alpha/src/components/module_{i:04}.rs\n"
        ));
    }
    huge_compound.push('\n');
    for i in 0..30 {
        huge_compound.push_str(&format!(
            "   Compiling dep_{i:02} v0.1.0 (/work/deps/dep_{i:02})\n"
        ));
    }
    huge_compound
        .push_str("    Finished `dev` profile [unoptimized + debuginfo] target(s) in 2.15s\n");
    assert!(huge_compound.len() > 64 * 1024);

    let mut huge_tab_compound = String::from(
        "On branch main\nChanges to be committed:\n  (use \"git restore --staged <file>...\" to unstage)\n",
    );
    for i in 0..1700 {
        huge_tab_compound.push_str(&format!(
            "\tmodified:   packages/service_alpha/src/components/module_{i:04}.rs\n"
        ));
    }
    for i in 0..200 {
        huge_tab_compound.push_str(&format!(
            "\tCompiling dep_{i:04} v0.1.0 (/work/dep_{i:04})\n"
        ));
    }
    assert!(huge_tab_compound.len() > 64 * 1024);

    for (label, payload) in [
        ("huge_compound", &huge_compound),
        ("huge_tab_compound", &huge_tab_compound),
    ] {
        for vcs_status_enabled in [true, false] {
            let store: Arc<dyn StashStore> = Arc::new(CountingStore::default());
            let mut req = request(payload);
            req.content_origin = ContentOrigin::CommandOutput;
            req.capabilities.recovery = tokenless_protocol::RecoveryMethod::Shell;
            let mut cfg = build_log_config();
            cfg.vcs_status_enabled = vcs_status_enabled;
            cfg.min_input_chars = 0;
            cfg.max_input_bytes = payload.len() + 1024;

            let run = PostToolPipeline::run(&req, &cfg, Some(&store));
            assert_eq!(
                run.response.content_type,
                Some(ContentType::BuildLog),
                "{label} vcs_status_enabled={vcs_status_enabled}"
            );
            assert_eq!(
                run.response.disposition,
                Disposition::Applied,
                "{label} vcs_status_enabled={vcs_status_enabled}"
            );
            assert!(
                run.response
                    .applied_operations
                    .contains(&AppliedOperation::BuildLogReduction),
                "{label} vcs_status_enabled={vcs_status_enabled}: {:?}",
                run.response.applied_operations
            );
        }
    }

    // >64 KiB status + non-status middle + >64 KiB status tail must not be
    // mislabeled as VcsStatus.
    let mut pure_status = String::from(
        "On branch main\nChanges to be committed:\n  (use \"git restore --staged <file>...\" to unstage)\n",
    );
    for i in 0..1700 {
        pure_status.push_str(&format!(
            "\tmodified:   packages/service_alpha/src/components/module_{i:04}.rs\n"
        ));
    }
    let huge_middle_compound = format!(
        "{pure_status}\n   Compiling demo v0.1.0 (/work/demo)\n    Finished `dev` profile [unoptimized + debuginfo] target(s) in 2.15s\n\n{pure_status}"
    );
    let mut req = request(&huge_middle_compound);
    req.content_origin = ContentOrigin::CommandOutput;
    let mut cfg = build_log_config();
    cfg.vcs_status_enabled = true;
    cfg.min_input_chars = 0;
    cfg.max_input_bytes = huge_middle_compound.len() + 1024;
    let run = PostToolPipeline::run(&req, &cfg, None);
    assert_eq!(run.response.content_type, Some(ContentType::PlainText));
    assert_eq!(run.response.disposition, Disposition::Passthrough);
}

#[test]
fn vcs_status_literal_brace_group_path_fails_open_without_reclassifying() {
    let input = "\
On branch main
Changes not staged for commit:
  (use \"git add <file>...\" to update what will be committed)
\tmodified:   dir/{a,b,c}
";
    let mut req = request(input);
    req.content_origin = ContentOrigin::CommandOutput;
    let mut cfg = build_log_config();
    cfg.vcs_status_enabled = true;
    cfg.min_input_chars = 0;

    let run = PostToolPipeline::run(&req, &cfg, None);
    assert_eq!(run.response.content_type, Some(ContentType::VcsStatus));
    assert_eq!(run.response.disposition, Disposition::NoSavings);
    assert_eq!(run.response.output, input);
    assert!(run.response.applied_operations.is_empty());
}
