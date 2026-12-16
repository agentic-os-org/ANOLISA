use super::*;

fn terminal_task(payload: &str) -> Task {
    let mut child = std::process::Command::new("/bin/sh")
        .args(["-c", "printf '%s' \"$1\"", "fixture", payload])
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::null())
        .spawn()
        .unwrap();
    let fd = child.stdout.as_mut().unwrap().as_raw_fd();
    let flags = OFlag::from_bits_truncate(fcntl(fd, FcntlArg::F_GETFL).unwrap());
    fcntl(fd, FcntlArg::F_SETFL(flags | OFlag::O_NONBLOCK)).unwrap();
    Task {
        child,
        origin: "fixture".into(),
        run_id: None,
        id: "fixture".into(),
        buffer: Vec::new(),
        deadline: Instant::now(),
        stage: Stage::Saving,
        finished: None,
        commit_plan: None,
        commit_not_started: false,
        terminal_received: false,
        protocol_invalid: false,
        output_closed: false,
    }
}

#[test]
fn only_a_complete_unique_terminal_can_resolve_shutdown_commit_state() {
    let failed = "{\"phase\":\"failed\",\"code\":\"Cosh.OAuth.StateUnavailable\",\"commit_not_started\":true}\n";
    for tail in ["", "{", "bad\n", failed] {
        let mut state = InlineState::default();
        state.auth.oauth_task = Some(terminal_task(&format!("{failed}{tail}")));
        assert!(!shutdown(&mut state));
        assert_eq!(
            state.auth.outcome.oauth_pending_commit.is_pending(),
            !tail.is_empty()
        );
    }
    let mut state = InlineState::default();
    let done = json!({"phase":"done","generation":1,"domain":"a".repeat(64)});
    state.auth.oauth_task = Some(terminal_task(&format!("{done}\n")));
    assert!(shutdown(&mut state));
    assert!(!state.auth.outcome.oauth_pending_commit.is_pending());
    state.auth.oauth_task = Some(terminal_task(&format!("{done}\n{{")));
    assert!(!shutdown(&mut state));
    assert!(state.auth.outcome.oauth_pending_commit.is_pending());
}

#[test]
fn late_done_during_failure_reports_the_saved_login_without_replaying() {
    for language in [Language::EnUs, Language::ZhCn] {
        let mut state = InlineState {
            language,
            ..Default::default()
        };
        let event = crate::runtime::prelude::AgentEvent::AuthRequired {
            run_id: "fixture-run".into(),
            request_id: "fixture-auth".into(),
            reason: "not_configured".into(),
            providers: ["aliyun_oauth_browser", "cosh_configure_model"]
                .into_iter()
                .map(|id| crate::runtime::prelude::AuthProviderInfo {
                    id: id.into(),
                    label: id.into(),
                    description: None,
                    description_zh_cn: None,
                    builtin_base_url: None,
                    fields: Vec::new(),
                })
                .collect(),
            error_message: None,
        };
        let events = crate::runtime::prelude::govern_agent_events_with_language(
            &[event],
            &crate::runtime::prelude::Policy::default(),
            language,
        )
        .events;
        crate::auth::runtime::record_auth_required(&mut state, &events);
        let done = json!({"phase":"done","generation":1,"domain":"a".repeat(64)});
        state.auth.oauth_task = Some(terminal_task(&format!("{done}\n")));
        let mut output = Vec::new();
        failure(&mut state, &mut output, "timeout").unwrap();
        let output = String::from_utf8(output).unwrap();
        assert!(
            output.contains(if language == Language::ZhCn {
                "登录已保存"
            } else {
                "Sign-in was saved"
            }),
            "{output}"
        );
        assert!(
            !output.contains("原登录未改变") && !output.contains("previous sign-in is unchanged")
        );
    }
}

#[test]
fn cancellation_and_late_saving_use_the_final_commit_facts() {
    for language in [Language::EnUs, Language::ZhCn] {
        let mut state = InlineState {
            language,
            ..Default::default()
        };
        state.auth.host = crate::auth::host::AuthHost::Guide;
        let done = json!({"phase":"done","generation":1,"domain":"a".repeat(64)});
        state.auth.oauth_task = Some(terminal_task(&format!("{done}\n")));
        let mut output = Vec::new();
        crate::auth::runtime::cancel_auth_panel(&mut state, &mut output).unwrap();
        let outcome = state.auth.outcome.message(crate::i18n::I18n::new(language));
        assert!(state.auth.outcome.committed_any(), "{outcome}");
        assert!(!outcome.contains("No configuration changed") && !outcome.contains("未更改配置"));
        let text = String::from_utf8(output).unwrap();
        assert!(
            text.contains(if language == Language::ZhCn {
                "登录已保存"
            } else {
                "Sign-in was saved"
            }),
            "{text}"
        );
        let mut state = InlineState {
            language,
            ..Default::default()
        };
        let mut task = terminal_task("{\"phase\":\"saving\"}\n");
        task.stage = Stage::Waiting;
        state.auth.oauth_task = Some(task);
        shutdown(&mut state);
        assert!(state.auth.outcome.oauth_pending_commit.is_pending());
        let mut output = Vec::new();
        recovery::show_cancel_result(&state, &mut output, false).unwrap();
        let text = String::from_utf8(output).unwrap();
        assert!(!text.contains("previous sign-in is unchanged") && !text.contains("原登录未改变"));
    }
}
