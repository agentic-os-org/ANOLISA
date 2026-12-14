use super::*;

fn vcs_log_input(count: usize) -> String {
    (0..count)
        .map(|i| {
            format!(
                concat!(
                    "commit {i:040x}\n",
                    "Author: Alice Developer <alice@example.com>\n",
                    "Date:   Tue Dec {day} 14:51:40 2026 +0800\n",
                    "\n",
                    "    feat(tokenless): commit summary number {i}\n",
                    "    \n",
                    "    Detailed rationale paragraph explaining why this change is safe\n",
                    "    and how existing contracts are preserved across callers.\n",
                    "    \n",
                    "    Additional verification context covering colored outputs, CRLF lines,\n",
                    "    host-trimmed EOF, and byte-exact Stash recovery under every adapter.\n",
                    "    \n",
                    "    Fixes: 18c436aa652c38de97c8c362b5339862dfc8db61 (\"fix(core): prior\")\n",
                    "    Signed-off-by: Alice Developer <alice@example.com>\n",
                    "\n",
                    " .../crates/tokenless-compressors/src/vcs/log.rs | 42 +++++++++---\n",
                    " 1 file changed, 30 insertions(+), 12 deletions(-)\n"
                ),
                i = i,
                day = 1 + (i % 20),
            )
        })
        .collect::<Vec<_>>()
        .join("\n")
}

#[test]
fn vcs_log_small_batch_is_lossless_with_zero_stash_even_with_shell_recovery() {
    let input = vcs_log_input(3);
    let concrete = Arc::new(CountingStore::default());
    let store: Arc<dyn StashStore> = concrete.clone();

    let mut req = request(&input);
    req.content_origin = ContentOrigin::CommandOutput;
    req.capabilities.recovery = tokenless_protocol::RecoveryMethod::Shell;
    let mut cfg = build_log_config();
    cfg.vcs_log_enabled = true;
    cfg.require_reversibility = true;
    let run = PostToolPipeline::run(&req, &cfg, Some(&store));

    assert_eq!(run.response.disposition, Disposition::Applied);
    assert_eq!(run.response.content_type, Some(ContentType::VcsLog));
    assert_eq!(
        run.response.applied_operations,
        [AppliedOperation::VcsLogReduction]
    );
    assert_eq!(run.response.recoverability, Recoverability::Lossless);
    assert!(run.response.stash_keys.is_empty());
    assert_eq!(concrete.stash_calls.load(Ordering::Relaxed), 0);
    assert!(
        run.response
            .output
            .contains("0000000000000000000000000000000000000000")
    );
    assert!(run.response.output.contains("Detailed rationale paragraph"));
}

#[test]
fn vcs_log_large_batch_uses_stage2_stash_and_commits_key() {
    let input = vcs_log_input(12);
    let concrete = Arc::new(CountingStore::default());
    let store: Arc<dyn StashStore> = concrete.clone();

    let mut req = request(&input);
    req.content_origin = ContentOrigin::CommandOutput;
    req.capabilities.recovery = tokenless_protocol::RecoveryMethod::Shell;
    let mut cfg = build_log_config();
    cfg.vcs_log_enabled = true;
    cfg.require_reversibility = true;
    let run = PostToolPipeline::run(&req, &cfg, Some(&store));

    assert_eq!(run.response.disposition, Disposition::Applied);
    assert_eq!(run.response.content_type, Some(ContentType::VcsLog));
    assert_eq!(
        run.response.applied_operations,
        [AppliedOperation::VcsLogReduction]
    );
    assert_eq!(run.response.recoverability, Recoverability::Retrievable);
    assert_eq!(run.response.stash_keys.len(), 1);
    assert_eq!(concrete.len(), 1);
    let key = &run.response.stash_keys[0];
    assert_eq!(
        concrete.retrieve(key).unwrap().as_deref(),
        Some(input.as_str())
    );
    assert!(
        run.response
            .output
            .contains(".../crates/tokenless-compressors/src/vcs/log.rs (42)")
    );
    assert!(!run.response.output.contains("Detailed rationale paragraph"));
}

#[test]
fn vcs_log_large_batch_degrades_to_lossless_without_recovery() {
    let input = vcs_log_input(12);
    let mut req = request(&input);
    req.content_origin = ContentOrigin::CommandOutput;
    req.capabilities.recovery = tokenless_protocol::RecoveryMethod::None;
    let mut cfg = build_log_config();
    cfg.vcs_log_enabled = true;
    cfg.require_reversibility = true;
    let run = PostToolPipeline::run(&req, &cfg, None);

    assert_eq!(run.response.disposition, Disposition::Applied);
    assert_eq!(run.response.content_type, Some(ContentType::VcsLog));
    assert_eq!(run.response.recoverability, Recoverability::Lossless);
    assert!(run.response.stash_keys.is_empty());
    assert!(run.response.output.contains("Detailed rationale paragraph"));
}

#[test]
fn vcs_log_kill_switch_gates_wire_label_to_plain_text() {
    let input = vcs_log_input(6);
    let mut req = request(&input);
    req.content_origin = ContentOrigin::CommandOutput;
    let mut cfg = build_log_config();
    cfg.vcs_log_enabled = false;
    let run = PostToolPipeline::run(&req, &cfg, None);

    assert_eq!(run.response.disposition, Disposition::Passthrough);
    assert_eq!(run.response.content_type, Some(ContentType::PlainText));
    assert!(run.response.applied_operations.is_empty());
    assert_eq!(run.response.output, input);
}

#[test]
fn vcs_log_skips_non_command_origins_errors_and_search_protected_outputs() {
    let input = vcs_log_input(6);
    for (origin, status, exit_code, command, expected_disposition) in [
        (
            ContentOrigin::FileRead,
            ToolResultStatus::Success,
            None,
            Some("cat log.txt"),
            Disposition::Passthrough,
        ),
        (
            ContentOrigin::ApiResponse,
            ToolResultStatus::Success,
            None,
            None,
            Disposition::Passthrough,
        ),
        (
            ContentOrigin::CommandOutput,
            ToolResultStatus::Error,
            Some(1),
            Some("git log"),
            Disposition::Passthrough,
        ),
        (
            ContentOrigin::CommandOutput,
            ToolResultStatus::Success,
            None,
            Some("rg commit log.txt"),
            Disposition::NoSavings,
        ),
    ] {
        let mut req = request(&input);
        req.content_origin = origin;
        req.status = status;
        req.exit_code = exit_code;
        req.command = command.map(str::to_owned);
        let mut cfg = build_log_config();
        cfg.vcs_log_enabled = true;
        let run = PostToolPipeline::run(&req, &cfg, None);
        assert_eq!(run.response.disposition, expected_disposition);
        assert!(run.response.applied_operations.is_empty());
        assert_eq!(run.response.output, input);
    }
}

#[test]
fn vcs_log_dry_run_rolls_back_stash_with_zero_leaks() {
    let input = vcs_log_input(12);
    let concrete = Arc::new(CountingStore::default());
    let store: Arc<dyn StashStore> = concrete.clone();

    let mut req = request(&input);
    req.content_origin = ContentOrigin::CommandOutput;
    req.capabilities.recovery = tokenless_protocol::RecoveryMethod::Shell;
    let mut cfg = build_log_config();
    cfg.vcs_log_enabled = true;
    cfg.compression_enabled = false;
    let run = PostToolPipeline::run(&req, &cfg, Some(&store));

    assert_eq!(run.response.disposition, Disposition::DryRun);
    assert_eq!(run.response.output, input);
    assert!(run.response.stash_keys.is_empty());
    assert_eq!(concrete.len(), 0);
}
