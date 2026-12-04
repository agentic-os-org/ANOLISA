//! Unit tests for the `/auth` slash-command state machine.

#[path = "default_name_tests.rs"]
mod default_name_tests;

use super::{
    apply_aliyun_prepare, begin_sysom_shortcut, clear_ecs_auth_source_for_manual_aliyun_edit,
    clear_observed_model_after_provider_change, clear_observed_model_after_provider_delete,
    ecs_ram_role_prepare, handle_auth_answer, restore_after_configure_failure,
    should_apply_aliyun_prepare_after_field, should_apply_aliyun_prepare_for_edit,
    should_apply_aliyun_prepare_on_provider_selection, AuthBackend, AuthFieldInfo,
    AuthManagementEntry, AuthPhase, AuthProviderInfo, CoreAuthPrepare, DeleteConfirmationOutcome,
    EcsRamRolePrepare, ExistingProvider, InlineState, RuntimeAuthState, ShellEvent, SysomMenu,
};
use crate::adapter::{AdapterInstance, FakeAgentAdapter};
use crate::auth::capture::auth_capture_id;
use crate::auth::menu::management_entry;
use crate::auth::prompt::auth_validation_body;
use crate::auth::render_auth_card_actions;
use std::collections::HashMap;

fn trial_state_adapter(state: serde_json::Value) -> (tempfile::TempDir, AdapterInstance) {
    registry_reply_adapter(serde_json::json!({"success": true, "data": state}))
}

fn registry_reply_adapter(reply: serde_json::Value) -> (tempfile::TempDir, AdapterInstance) {
    use std::os::unix::fs::PermissionsExt;
    let dir = tempfile::tempdir().unwrap();
    let script = dir.path().join("registry.sh");
    let reply = reply.to_string();
    std::fs::write(
        &script,
        format!(
            "#!/bin/sh\nread -r request\nprintf '%s\\n' \"$request\" >> \"$0.requests\"\nprintf '%s\\n' '{}'\n",
            reply.replace('\'', "'\\''")
        ),
    )
    .unwrap();
    std::fs::set_permissions(&script, std::fs::Permissions::from_mode(0o755)).unwrap();
    let adapter = AdapterInstance::CoshCore(crate::adapter::CoshCoreAdapter::new(
        script.to_string_lossy(),
        false,
    ));
    (dir, adapter)
}

#[test]
fn review_initial_state_failure_finishes_only_guide_management_without_writes() {
    use std::os::unix::fs::PermissionsExt;

    for response in [
        "",
        "printf '%s\\n' '{\"success\":false,\"error\":\"fixture initial state unavailable\"}'\n",
        "printf '%s\\n' '{'\n",
    ] {
        for host in [
            crate::auth::host::AuthHost::Guide,
            crate::auth::host::AuthHost::Shell,
        ] {
            let dir = tempfile::tempdir().unwrap();
            let script = dir.path().join("registry.sh");
            std::fs::write(
                &script,
                format!("#!/bin/sh\nread -r request\nprintf '%s\\n' \"$request\" >> \"$0.requests\"\n{response}"),
            )
            .unwrap();
            std::fs::set_permissions(&script, std::fs::Permissions::from_mode(0o755)).unwrap();
            let adapter = AdapterInstance::CoshCore(crate::adapter::CoshCoreAdapter::new(
                script.to_string_lossy(),
                false,
            ));
            let mut state = InlineState::default();
            state.auth.host = host;
            let mut output = Vec::new();
            super::trigger_auth_from_slash(&adapter, &mut state, &mut output).unwrap();
            let request: serde_json::Value = serde_json::from_str(
                std::fs::read_to_string(script.with_extension("sh.requests"))
                    .unwrap()
                    .trim(),
            )
            .unwrap();
            assert_eq!(request["action"], "state");
            assert!(state.auth.state.is_none());
            assert!(state.auth.ecs.is_none());
            assert!(state.auth.ecs_trial.preference_job.is_none());
            assert!(!state.auth.guide_submitted);
            assert!(String::from_utf8(output)
                .unwrap()
                .contains("Auth unavailable"));
            if host.is_guide() {
                assert!(
                    state.auth.exit_requested,
                    "failed initialization kept Guide running"
                );
                assert_eq!(
                    state.auth.outcome.reason,
                    crate::runtime::guide::result::EndReason::Failed
                );
                assert!(state
                    .auth
                    .outcome
                    .error
                    .as_deref()
                    .is_some_and(|error| !error.is_empty()));
                assert!(!state.auth.outcome.committed_any());
                assert!(!state.auth.outcome.unconfirmed_any());
            } else {
                assert!(!state.auth.exit_requested);
                assert!(state.auth.outcome.is_quiet());
            }
        }
    }
}

#[test]
fn ecs_builtin_state_probe_is_explicit_and_non_ecs_has_no_trial_row() {
    let (dir, adapter) = trial_state_adapter(serde_json::json!({
        "templates": [{"id":"openai_compat","label":"OpenAI","fields":[]}],
        "saved_providers": [],
        "trial_preferences": {"auto_use": true},
        "ecs_trial": {"available": false,"active": false,"model":"ecs-model"}
    }));
    let mut state = InlineState::default();
    super::trigger_auth_from_slash(&adapter, &mut state, &mut Vec::new()).unwrap();
    let request: serde_json::Value = serde_json::from_str(
        std::fs::read_to_string(dir.path().join("registry.sh.requests"))
            .unwrap()
            .lines()
            .next()
            .unwrap(),
    )
    .unwrap();
    assert_eq!(request["params"]["probe_ecs_trial"], true);
    let auth = state.auth.state.as_ref().unwrap();
    assert_eq!(auth.phase, AuthPhase::ManagingProviders);
    assert_eq!(
        crate::auth::menu::management_entries(&auth.sysom, 0),
        vec![
            AuthManagementEntry::AlibabaCloudLogin,
            AuthManagementEntry::AddNew
        ]
    );
}

#[test]
fn review5_non_ecs_identity_edit_uses_manual_credentials_without_identity_source() {
    let (_dir, adapter) = trial_state_adapter(serde_json::json!({
        "templates": [{"id":"aliyun","label":"Aliyun","fields":[
            {"name":"access_key_id","label":"AK","secret":true,"required":true},
            {"name":"access_key_secret","label":"SK","secret":true,"required":true}
        ]}],
        "saved_providers": [{"provider_id":"saved-identity","provider_type":"aliyun",
            "auth_source":"ecs_identity","active":true,"model":"qwen3.7-plus"}],
        "trial_preferences": {"auto_use":true},
        "ecs_trial": {"available":false,"active":false,"model":"qwen3.7-plus"}
    }));
    let mut state = InlineState::default();
    super::trigger_auth_from_slash(&adapter, &mut state, &mut Vec::new()).unwrap();
    let auth = state.auth.state.as_mut().unwrap();
    auth.phase = AuthPhase::ProviderAction { provider_idx: 0 };
    auth.selected_provider = 0;
    let id = auth_capture_id(auth);
    handle_auth_answer(&adapter, &mut state, &id, "", &mut Vec::new()).unwrap();
    let auth = state.auth.state.as_ref().unwrap();
    assert_eq!(auth.phase, AuthPhase::FillingField);
    assert_eq!(
        auth.editing_provider_name.as_deref(),
        Some("saved-identity")
    );
    assert!(!auth.collected_values.contains_key("auth_source"));
    assert_eq!(auth.current_field_info().unwrap().name, "access_key_id");
}

#[test]
fn review5_alternate_identity_activation_unblocks_only_explicit_identity_selection() {
    for source in ["ecs_identity", "ecs_ram_role"] {
        let (_dir, adapter) = trial_state_adapter(serde_json::json!({
            "templates": [{"id":"aliyun","label":"Aliyun","fields":[]}],
            "saved_providers": [
                {"provider_id":"builtin","provider_type":"aliyun","auth_source":"ecs_identity","active":true,"model":"trial-model"},
                {"provider_id":"alternate","provider_type":"aliyun","auth_source":source,"active":false,"model":"alternate-model"}
            ],
            "trial_preferences": {"auto_use":false},
            "ecs_trial": {"available":true,"active":true,"model":"trial-model","provider_id":"builtin"}
        }));
        let mut state = InlineState::default();
        state.auth.ecs_trial.auto_use_allowed = false;
        state.auth.ecs_trial.disable_save_failed = true;
        state.auth.ecs_trial.cancelled_question = true;
        super::trigger_auth_from_slash(&adapter, &mut state, &mut Vec::new()).unwrap();
        let provider = state.auth.state.as_ref().unwrap().existing_providers[0].clone();
        assert_eq!(provider.name, "alternate");
        super::super::activation::activate_provider(
            &adapter,
            &mut state,
            &provider,
            &mut Vec::new(),
        )
        .unwrap();
        assert_eq!(
            state.auth.ecs_trial.auto_use_allowed,
            source == "ecs_identity"
        );
        assert_eq!(
            state.auth.ecs_trial.disable_save_failed,
            source != "ecs_identity"
        );
        assert!(state.auth.ecs_trial.cancelled_question);
    }
}

#[test]
fn ecs_builtin_menu_marks_current_and_uses_core_model() {
    let (_dir, adapter) = trial_state_adapter(serde_json::json!({
        "templates": [{"id":"openai_compat","label":"OpenAI","fields":[]}],
        "saved_providers": [],
        "trial_preferences": {"auto_use": true},
        "ecs_trial": {"available": true,"active": true,"model":"ecs-model-from-core"}
    }));
    let mut state = InlineState::default();
    super::trigger_auth_from_slash(&adapter, &mut state, &mut Vec::new()).unwrap();
    let auth = state.auth.state.as_ref().unwrap();
    let options = crate::auth::menu::management_options(&auth.sysom, &auth.existing_providers);
    assert!(options[0].contains("[active]"), "{options:?}");
    assert!(options[0].contains("ecs-model-from-core"), "{options:?}");
}

#[test]
fn ecs_builtin_folds_only_its_provider_and_preserves_other_identity_configs() {
    let (_dir, adapter) = trial_state_adapter(serde_json::json!({
        "templates": [{"id":"aliyun","label":"Aliyun","fields":[]}],
        "saved_providers": [
            {"provider_id":"builtin-trial","provider_type":"aliyun","auth_source":"ecs_identity","active":true,"model":"builtin-model"},
            {"provider_id":"custom-identity","provider_type":"aliyun","auth_source":"ecs_identity","active":false,"model":"custom-model"},
            {"provider_id":"legacy-role","provider_type":"aliyun","auth_source":"ecs_ram_role","active":false,"model":"legacy-model"}
        ],
        "trial_preferences": {"auto_use":true},
        "ecs_trial": {"available":true,"active":true,"model":"builtin-model","provider_id":"builtin-trial"}
    }));
    let mut state = InlineState::default();
    super::trigger_auth_from_slash(&adapter, &mut state, &mut Vec::new()).unwrap();
    let auth = state.auth.state.as_ref().unwrap();
    let names: Vec<_> = auth
        .existing_providers
        .iter()
        .map(|provider| provider.name.as_str())
        .collect();
    assert_eq!(names, vec!["custom-identity", "legacy-role"]);
}

#[test]
fn ecs_builtin_keeps_disabled_entry_when_own_provider_is_current() {
    let (_dir, adapter) = trial_state_adapter(serde_json::json!({
        "templates": [{"id":"openai_compat","label":"OpenAI","fields":[]}],
        "saved_providers": [
            {"provider_id":"my-provider","provider_type":"openai_compat","active":true,"model":"own-model"}
        ],
        "trial_preferences": {"auto_use":false},
        "ecs_trial": {"available":true,"active":false,"model":"builtin-model","provider_id":null}
    }));
    let mut state = InlineState::default();
    state.personalization.foreground_model = Some("own-observed-model".into());
    super::trigger_auth_from_slash(&adapter, &mut state, &mut Vec::new()).unwrap();
    let auth = state.auth.state.as_ref().unwrap();
    let options = crate::auth::menu::management_options(&auth.sysom, &auth.existing_providers);
    assert!(options[0].contains("已关闭"), "{options:?}");
    assert!(options[0].contains("builtin-model"), "{options:?}");
    assert!(!options[0].contains("[active]"), "{options:?}");
    assert!(!options[0].contains("own-observed-model"), "{options:?}");
    assert!(options[2].contains("[active]"), "{options:?}");
}

#[test]
fn ecs_builtin_non_ecs_preserves_retry_disable_without_trial_entry() {
    let (_dir, adapter) = trial_state_adapter(serde_json::json!({
        "templates": [{"id":"openai_compat","label":"OpenAI","fields":[]}],
        "saved_providers": [],
        "trial_preferences": {"auto_use":false},
        "ecs_trial": {"available":false,"active":false,"model":"builtin-model"}
    }));
    let mut state = InlineState::default();
    state.auth.ecs_trial.disable_save_failed = true;
    super::trigger_auth_from_slash(&adapter, &mut state, &mut Vec::new()).unwrap();
    let auth = state.auth.state.as_ref().unwrap();
    assert_eq!(auth.phase, AuthPhase::ManagingProviders);
    assert_eq!(
        crate::auth::menu::management_entries(&auth.sysom, 0),
        vec![
            AuthManagementEntry::RetryTrialDisable,
            AuthManagementEntry::AlibabaCloudLogin,
            AuthManagementEntry::AddNew
        ]
    );
}

#[test]
fn ecs_builtin_legacy_core_preferences_keep_existing_provider_and_old_prepare() {
    let (_dir, adapter) = trial_state_adapter(serde_json::json!({
        "templates": [{"id":"openai_compat","label":"OpenAI","fields":[]}],
        "saved_providers": [
            {"provider_id":"my-provider","provider_type":"openai_compat","active":true,"model":"own-model"}
        ],
        "trial_preferences": {"auto_use":true}
    }));
    let mut state = InlineState::default();
    super::trigger_auth_from_slash(&adapter, &mut state, &mut Vec::new()).unwrap();
    let auth = state.auth.state.as_mut().unwrap();
    assert_eq!(auth.phase, AuthPhase::PreparingMenu);
    super::finish_sysom_menu_prepare(
        auth,
        crate::auth::host::AuthHost::Shell,
        Ok(serde_json::json!({"mode":"manual"})),
    );
    assert_eq!(auth.phase, AuthPhase::ManagingProviders);
    assert_eq!(
        crate::auth::menu::management_entries(&auth.sysom, auth.existing_providers.len()),
        vec![
            AuthManagementEntry::AlibabaCloudLogin,
            AuthManagementEntry::Existing(0),
            AuthManagementEntry::AddNew
        ]
    );
}

#[test]
fn ecs_builtin_legacy_prepare_preserves_failed_disable_retry() {
    let (_dir, adapter) = trial_state_adapter(serde_json::json!({
        "templates": [{"id":"openai_compat","label":"OpenAI","fields":[]}],
        "saved_providers": [],
        "trial_preferences": {"auto_use":true}
    }));
    let mut state = InlineState::default();
    state.auth.ecs_trial.disable_save_failed = true;
    state.auth.ecs_trial.auto_use_allowed = false;
    super::trigger_auth_from_slash(&adapter, &mut state, &mut Vec::new()).unwrap();
    let auth = state.auth.state.as_mut().unwrap();
    super::finish_sysom_menu_prepare(
        auth,
        crate::auth::host::AuthHost::Shell,
        Ok(serde_json::json!({"mode":"manual"})),
    );
    assert_eq!(
        crate::auth::menu::management_entries(&auth.sysom, 0),
        vec![
            AuthManagementEntry::RetryTrialDisable,
            AuthManagementEntry::AlibabaCloudLogin,
            AuthManagementEntry::AddNew
        ]
    );
    assert_eq!(auth.phase, AuthPhase::ManagingProviders);
}

fn delete_own_provider_reloading_trial(auto_use_allowed: bool) -> (InlineState, String) {
    let (_initial_dir, initial_adapter) = trial_state_adapter(serde_json::json!({
        "templates": [{"id":"openai_compat","label":"OpenAI","fields":[]}],
        "saved_providers": [
            {"provider_id":"my-provider","provider_type":"openai_compat","active":true,"model":"own-model"}
        ],
        "trial_preferences": {"auto_use":true},
        "ecs_trial": {"available":true,"active":false,"model":"old-trial-model"}
    }));
    let (_reloaded_dir, reloaded_adapter) = trial_state_adapter(serde_json::json!({
        "templates": [{"id":"openai_compat","label":"OpenAI","fields":[]}],
        "saved_providers": [],
        "trial_preferences": {"auto_use":true},
        "ecs_trial": {"available":true,"active":true,"model":"current-trial-model"}
    }));
    let mut state = InlineState::default();
    state.auth.ecs_trial.auto_use_allowed = auto_use_allowed;
    state.auth.ecs_trial.disable_save_failed = !auto_use_allowed;
    super::trigger_auth_from_slash(&initial_adapter, &mut state, &mut Vec::new()).unwrap();
    let auth = state.auth.state.as_mut().unwrap();
    auth.phase = AuthPhase::ConfirmDelete { provider_idx: 0 };
    auth.selected_provider = 1;
    let id = auth_capture_id(auth);
    let mut output = Vec::new();
    assert!(handle_auth_answer(&reloaded_adapter, &mut state, &id, "", &mut output).unwrap());
    (state, String::from_utf8(output).unwrap())
}

#[test]
fn ecs_builtin_delete_refreshes_current_and_model_from_core() {
    let (state, output) = delete_own_provider_reloading_trial(true);
    let auth = state.auth.state.as_ref().unwrap();
    let options = crate::auth::menu::management_options(&auth.sysom, &auth.existing_providers);
    assert!(options[0].contains("[active]"), "{options:?}");
    assert!(options[0].contains("current-trial-model"), "{options:?}");
    assert!(
        !output.contains("Select a provider to make it active."),
        "{output}"
    );
}

#[test]
fn ecs_builtin_delete_refresh_preserves_session_block_and_disable_retry() {
    let (state, _output) = delete_own_provider_reloading_trial(false);
    let auth = state.auth.state.as_ref().unwrap();
    let options = crate::auth::menu::management_options(&auth.sysom, &auth.existing_providers);
    assert_eq!(
        crate::auth::menu::management_entry(&auth.sysom, 0, 0),
        AuthManagementEntry::RetryTrialDisable
    );
    assert!(options[1].contains("current-trial-model"), "{options:?}");
    assert!(options[1].contains("已关闭"), "{options:?}");
    assert!(!options[1].contains("[active]"), "{options:?}");
    assert!(!state.auth.ecs_trial.auto_use_allowed);
    assert!(state.auth.ecs_trial.disable_save_failed);
}

/// Any registry round-trip through this adapter fails, so reaching the ECS metadata
/// service a second time turns into a visible error instead of a silent probe.
fn adapter_without_registry() -> AdapterInstance {
    AdapterInstance::Fake(FakeAgentAdapter)
}

#[test]
fn validation_notice_explains_work_and_openai_fallback_cost() {
    let ordinary = auth_validation_body("deepseek", None);
    assert!(ordinary[0].contains("endpoint, credentials, and model"));
    assert_eq!(ordinary.len(), 1);

    let compatible = auth_validation_body("openai_compat", None);
    assert!(compatible
        .iter()
        .any(|line| line.contains("very small charge")));
    assert!(compatible.iter().any(|line| line.contains("max_tokens=1")));

    let dashscope = auth_validation_body("dashscope", None);
    assert!(dashscope
        .iter()
        .any(|line| line.contains("very small charge")));

    for plan in ["coding_plan", "token_plan"] {
        let notice = auth_validation_body(plan, None);
        assert!(notice.iter().any(|line| line.contains("amount of quota")));
        assert!(notice.iter().any(|line| line.contains("max_tokens=1")));
    }

    let manual_aliyun = auth_validation_body("aliyun", None);
    assert!(manual_aliyun
        .iter()
        .any(|line| line.contains("very small charge")));
    let ecs_aliyun = auth_validation_body("aliyun", Some("ecs_ram_role"));
    assert_eq!(ecs_aliyun.len(), 1);
}

fn template(id: &str) -> AuthProviderInfo {
    AuthProviderInfo {
        id: id.to_string(),
        label: id.to_string(),
        description: None,
        description_zh_cn: None,
        builtin_base_url: None,
        fields: Vec::new(),
    }
}

fn ecs_prepare() -> EcsRamRolePrepare {
    EcsRamRolePrepare {
        instance_id: "i-test-1".to_string(),
        console_url: "https://example.invalid/guide/cosh?instance=i-test-1".to_string(),
        values: HashMap::from([("auth_source".to_string(), "ecs_ram_role".to_string())]),
    }
}

fn slash_auth_state(templates: &[&str], sysom: SysomMenu) -> RuntimeAuthState {
    RuntimeAuthState {
        id: "auth-slash".to_string(),
        request_id: "slash".to_string(),
        phase: AuthPhase::ManagingProviders,
        providers: templates.iter().copied().map(template).collect(),
        selected_provider: 0,
        current_field: 0,
        collected_values: HashMap::new(),
        field_input: String::new(),
        field_error: None,
        field_capture_revision: 0,
        existing_providers: Vec::new(),
        editing_provider_name: None,
        default_provider_id: false,
        from_sysom_shortcut: false,
        error_message: None,
        backend: AuthBackend::CoreRegistry,
        sysom,
    }
}

#[test]
fn manual_prepare_mode_is_not_an_ecs_challenge() {
    assert!(ecs_ram_role_prepare(CoreAuthPrepare {
        mode: "manual".to_string(),
        instance_id: None,
        console_url: None,
        values: HashMap::new(),
    })
    .is_none());

    let prepare = ecs_ram_role_prepare(CoreAuthPrepare {
        mode: "ecs_ram_role".to_string(),
        instance_id: Some("i-test-1".to_string()),
        console_url: Some("https://example.invalid/guide".to_string()),
        values: HashMap::from([("auth_source".to_string(), "ecs_ram_role".to_string())]),
    })
    .expect("ecs mode is a challenge");
    assert_eq!(prepare.instance_id, "i-test-1");
    assert_eq!(
        prepare.values.get("auth_source").map(String::as_str),
        Some("ecs_ram_role")
    );

    let mut auth = slash_auth_state(&["aliyun"], SysomMenu::on_manual());
    assert!(!apply_aliyun_prepare(&mut auth));
    assert_eq!(auth.phase, AuthPhase::ManagingProviders);
}

/// Regression for #6717: an agent question arriving while the user is
/// blind-typing a secret auth field must not take over the raw-input
/// capture. The question card renders free text in the clear and routes its
/// Enter to the question answer path, so preempting the masked auth field
/// echoed the secret and leaked it to the agent.
#[test]
fn an_agent_question_cannot_preempt_the_secret_auth_field() {
    use crate::raw_input::RawInputCapture;
    use crate::runtime::controller::pending_card_capture;
    use crate::types::{
        AgentEvent, GovernanceDecision, GovernancePolicyDecision, GovernedEvent,
        QuestionSelectionMode,
    };

    let mut state = InlineState::default();

    // A free-text question is recorded while auth owns the screen; before the
    // fix it outranked the auth panel in pending_card_capture.
    let events = vec![GovernedEvent {
        decision: GovernanceDecision::Display,
        policy_decision: GovernancePolicyDecision::DisplayOnly,
        event: AgentEvent::UserQuestion {
            run_id: "run-test".to_string(),
            provider_request_id: Some("provider-question".to_string()),
            question: "Choose".to_string(),
            options: Vec::new(),
            allow_free_text: true,
            selection_mode: QuestionSelectionMode::Single,
        },
        reason: "display".to_string(),
        display_text: String::new(),
        auto_execute: false,
    }];
    crate::question::runtime::record_user_questions(
        &mut state,
        &events,
        crate::agent::run::AgentRunOrigin::Standard,
        Some("owner"),
    );
    assert!(crate::question::runtime::has_pending_question(&state));

    // Auth is part-way through a secret field.
    let mut auth = slash_auth_state(&["dashscope"], SysomMenu::on_manual());
    auth.phase = AuthPhase::FillingField;
    auth.providers[0].fields = vec![AuthFieldInfo {
        name: "api_key".to_string(),
        label: "API Key".to_string(),
        hint: None,
        secret: true,
        required: true,
        placeholder: None,
    }];
    auth.field_input = "sk-typed-so-far".to_string();
    state.auth.state = Some(auth);

    // The masked auth field keeps the capture: remaining keystrokes stay
    // hidden and the trailing Enter goes to the auth handler.
    assert!(matches!(
        pending_card_capture(&state),
        Some(RawInputCapture::TextQuestion { secret: true, .. })
    ));

    // Once auth finishes the queued question takes over; nothing is lost.
    state.auth.state = None;
    assert!(matches!(
        pending_card_capture(&state),
        Some(RawInputCapture::Question {
            allow_free_text: true,
            ..
        })
    ));
}

#[test]
fn menu_prepare_preserves_oauth_source_markers() {
    for source in ["oauth_active", "oauth_needs_login"] {
        let mut menu = SysomMenu::default();
        menu.refresh_oauth(source);
        let mut auth = slash_auth_state(&["aliyun"], menu);
        let before = crate::auth::menu::management_options(&auth.sysom, &[]);
        super::finish_sysom_menu_prepare(
            &mut auth,
            crate::auth::host::AuthHost::Shell,
            Ok(serde_json::json!({"mode":"manual"})),
        );
        assert_eq!(
            crate::auth::menu::management_options(&auth.sysom, &[]),
            before
        );
    }
}

#[test]
fn sysom_shortcut_requires_name_for_an_existing_aliyun_type() {
    let mut auth = slash_auth_state(
        &["dashscope", "openai_compat", "aliyun"],
        SysomMenu::on_ecs(ecs_prepare()),
    );
    auth.providers[2].fields = vec![field("provider_id", "Provider ID", false)];
    auth.existing_providers = vec![ExistingProvider {
        name: "prod".to_string(),
        provider_type: "aliyun".to_string(),
        ..saved_dashscope()
    }];

    assert!(begin_sysom_shortcut(&mut auth));

    // The aliyun template is reused as-is; SysOM is not a provider type of its own.
    assert_eq!(auth.current_provider().id, "aliyun");
    assert_eq!(auth.phase, AuthPhase::FillingField);
    // Field 0 is the injected Provider ID, so the shortcut cannot overwrite a config.
    assert_eq!(auth.current_field, 0);
    assert!(auth.editing_provider_name.is_none());
    assert!(auth.collected_values.is_empty());
}

#[test]
fn sysom_shortcut_without_an_aliyun_template_reports_failure() {
    let mut auth = slash_auth_state(&["dashscope"], SysomMenu::on_ecs(ecs_prepare()));

    assert!(!begin_sysom_shortcut(&mut auth));
    assert_eq!(auth.phase, AuthPhase::ManagingProviders);
}

#[test]
fn first_sysom_provider_skips_the_name_field() {
    let mut auth = slash_auth_state(&["aliyun"], SysomMenu::on_ecs(ecs_prepare()));
    auth.providers[0].fields = vec![
        field("provider_id", "Provider ID", false),
        field("access_key_id", "Access Key ID", true),
    ];

    assert!(begin_sysom_shortcut(&mut auth));
    assert_eq!(
        auth.collected_values.get("provider_id").map(String::as_str),
        Some("aliyun")
    );
    assert_eq!(auth.current_field, 1);
}

#[test]
fn every_first_provider_uses_its_own_default_name() {
    for id in [
        "aliyun",
        "dashscope",
        "coding_plan",
        "token_plan",
        "openai_compat",
    ] {
        let mut auth = slash_auth_state(&[id], SysomMenu::on_manual());
        auth.phase = AuthPhase::SelectingProvider;
        auth.providers[0].fields = vec![
            field("provider_id", "Provider ID", false),
            field("api_key", "API Key", true),
        ];
        let mut state = InlineState::default();
        state.auth.state = Some(auth);

        answer_selected_row(&mut state);

        let auth = state.auth.state.as_ref().unwrap();
        assert_eq!(
            auth.collected_values.get("provider_id").map(String::as_str),
            Some(id)
        );
        assert_eq!(
            auth.current_field_info().map(|field| field.name.as_str()),
            Some("api_key")
        );
    }
}

#[test]
fn same_type_custom_name_and_cross_type_collision_require_naming() {
    for (name, provider_type) in [("prod", "aliyun"), ("aliyun", "dashscope")] {
        let mut auth = slash_auth_state(&["aliyun"], SysomMenu::on_manual());
        auth.phase = AuthPhase::SelectingProvider;
        auth.providers[0].fields = vec![field("provider_id", "Provider ID", false)];
        auth.existing_providers = vec![ExistingProvider {
            name: name.to_string(),
            provider_type: provider_type.to_string(),
            ..saved_dashscope()
        }];
        let mut state = InlineState::default();
        state.auth.state = Some(auth);

        answer_selected_row(&mut state);

        let auth = state.auth.state.as_ref().unwrap();
        assert_eq!(auth.current_field, 0);
        assert!(!auth.collected_values.contains_key("provider_id"));
    }
}

#[test]
fn active_run_selection_preserves_the_first_credential_field() {
    for name in ["api_key", "base_url", "access_key_id"] {
        let mut auth = slash_auth_state(&["openai_compat"], SysomMenu::default());
        auth.backend = AuthBackend::ActiveRun;
        auth.phase = AuthPhase::SelectingProvider;
        auth.providers[0].fields = vec![field(name, name, true)];
        let mut state = InlineState::default();
        state.auth.state = Some(auth);

        answer_selected_row(&mut state);

        let auth = state.auth.state.as_ref().unwrap();
        assert_eq!(
            auth.current_field_info().map(|field| field.name.as_str()),
            Some(name)
        );
        assert!(!auth.collected_values.contains_key("provider_id"));
    }
}

#[test]
fn prefetched_challenge_is_applied_without_probing_ecs_again() {
    let mut auth = slash_auth_state(&["aliyun"], SysomMenu::on_ecs(ecs_prepare()));
    auth.collected_values
        .insert("provider_id".to_string(), "sysom-trial".to_string());
    auth.collected_values
        .insert("access_key_id".to_string(), "stale-ak".to_string());

    let applied = apply_aliyun_prepare(&mut auth);

    assert!(applied);
    assert_eq!(
        auth.phase,
        AuthPhase::AliyunEcsChallenge {
            instance_id: "i-test-1".to_string(),
            console_url: "https://example.invalid/guide/cosh?instance=i-test-1".to_string(),
        }
    );
    assert_eq!(
        auth.collected_values.get("auth_source").map(String::as_str),
        Some("ecs_ram_role")
    );
    assert!(!auth.collected_values.contains_key("access_key_id"));
    assert_eq!(
        auth.collected_values.get("provider_id").map(String::as_str),
        Some("sysom-trial")
    );
}

#[test]
fn waiting_ecs_authorization_does_not_offer_a_confirmation_action() {
    let mut auth = slash_auth_state(&["aliyun"], SysomMenu::on_ecs(ecs_prepare()));
    assert!(apply_aliyun_prepare(&mut auth));
    let mut state = InlineState::default();
    state.auth.state = Some(auth);
    assert!(matches!(
        crate::auth::capture::pending_auth_capture(&state),
        Some(crate::runtime::prelude::RawInputCapture::Question {
            option_count: 0,
            ..
        })
    ));
    let mut output = Vec::new();
    crate::auth::prompt::render_current_auth_panel(&mut state, &mut output).unwrap();
    assert!(!String::from_utf8(output)
        .unwrap()
        .contains("I have authorized"));
}

#[test]
fn unavailable_ecs_credentials_keep_the_authorization_challenge() {
    let mut auth = slash_auth_state(&["aliyun"], SysomMenu::on_ecs(ecs_prepare()));
    auth.phase = AuthPhase::AliyunEcsChallenge {
        instance_id: "i-test-1".to_string(),
        console_url: "https://example.invalid/guide".to_string(),
    };

    restore_after_configure_failure(&mut auth, Some("credential_source_unavailable"), None);

    assert!(matches!(auth.phase, AuthPhase::AliyunEcsChallenge { .. }));
}

/// Slash-auth state on an ECS host with one saved DashScope provider.
fn ecs_state_with_saved_dashscope() -> InlineState {
    let mut auth = slash_auth_state(
        &["dashscope", "openai_compat", "aliyun"],
        SysomMenu::on_ecs(ecs_prepare()),
    );
    auth.existing_providers = vec![saved_dashscope()];
    let mut state = InlineState::default();
    state.auth.state = Some(auth);
    state
}

fn saved_dashscope() -> ExistingProvider {
    ExistingProvider {
        name: "qwen-prod".to_string(),
        provider_type: "dashscope".to_string(),
        label: "DashScope".to_string(),
        model: "qwen3.7-plus".to_string(),
        is_active: true,
        editable: true,
        source: "user".to_string(),
        base_url: None,
        api_key_mask: Some("\u{2022}\u{2022}".to_string()),
        access_key_id_mask: None,
        access_key_secret_mask: None,
        security_token_mask: None,
        auth_source: None,
    }
}

/// Answers the panel with the row currently selected, discarding the rendered output.
fn answer_selected_row(state: &mut InlineState) {
    let id = state.auth.state.as_ref().expect("auth state").id.clone();
    let mut output = Vec::new();
    assert!(
        handle_auth_answer(&adapter_without_registry(), state, &id, "", &mut output)
            .expect("panel answer"),
        "answer was not routed to the auth panel"
    );
}

#[test]
fn menu_rows_below_the_shortcut_still_open_their_provider_action_menu() {
    let mut state = ecs_state_with_saved_dashscope();
    // Row 3 of [SysOM, Alibaba Cloud login, qwen-prod, + Add new provider].
    state
        .auth
        .state
        .as_mut()
        .expect("auth state")
        .selected_provider = 2;

    answer_selected_row(&mut state);

    let auth = state.auth.state.as_ref().expect("auth state");
    assert_eq!(auth.phase, AuthPhase::ProviderAction { provider_idx: 0 });
}

#[test]
fn the_last_menu_row_still_adds_a_new_provider() {
    let mut state = ecs_state_with_saved_dashscope();
    state
        .auth
        .state
        .as_mut()
        .expect("auth state")
        .selected_provider = 3;

    answer_selected_row(&mut state);

    let auth = state.auth.state.as_ref().expect("auth state");
    assert_eq!(auth.phase, AuthPhase::SelectingProvider);
    assert_eq!(auth.selected_provider, 0);
}

#[test]
fn the_first_menu_row_starts_the_sysom_shortcut() {
    let mut state = ecs_state_with_saved_dashscope();

    answer_selected_row(&mut state);

    let auth = state.auth.state.as_ref().expect("auth state");
    assert!(matches!(auth.phase, AuthPhase::AliyunEcsChallenge { .. }));
    assert_eq!(auth.current_provider().id, "aliyun");
    assert_eq!(
        auth.collected_values.get("provider_id").map(String::as_str),
        Some("aliyun")
    );
}

#[test]
fn cancelling_a_provider_action_returns_to_the_row_it_came_from() {
    let mut state = ecs_state_with_saved_dashscope();
    {
        let auth = state.auth.state.as_mut().expect("auth state");
        auth.phase = AuthPhase::ProviderAction { provider_idx: 0 };
        // An active provider offers Edit, Delete, Cancel.
        auth.selected_provider = 2;
    }

    answer_selected_row(&mut state);

    let auth = state.auth.state.as_ref().expect("auth state");
    assert_eq!(auth.phase, AuthPhase::ManagingProviders);
    // Row 3: the SysOM shortcut and the Alibaba Cloud login row come first.
    assert_eq!(auth.selected_provider, 2);
}

#[test]
fn deleting_the_promoted_provider_restores_the_shortcut_row() {
    let mut auth = slash_auth_state(&["aliyun"], SysomMenu::on_ecs(ecs_prepare()));
    auth.existing_providers = vec![ExistingProvider {
        name: "sysom-trial".to_string(),
        provider_type: "aliyun".to_string(),
        auth_source: Some("ecs_ram_role".to_string()),
        ..saved_dashscope()
    }];
    auth.sysom.sync(&mut auth.existing_providers);
    assert!(auth.sysom.promoted());

    // What `submit_delete_confirmation` does after reloading the saved providers.
    auth.existing_providers = vec![saved_dashscope()];
    auth.sysom.sync(&mut auth.existing_providers);

    assert!(!auth.sysom.promoted());
    assert_eq!(
        management_entry(&auth.sysom, auth.existing_providers.len(), 0),
        AuthManagementEntry::SysomShortcut
    );
}

#[test]
fn without_a_prefetched_challenge_prepare_is_queued_without_registry_io() {
    let mut auth = slash_auth_state(&["aliyun"], SysomMenu::default());
    assert!(apply_aliyun_prepare(&mut auth));
    assert_eq!(auth.phase, AuthPhase::AliyunEcsPreparing);
}

#[test]
fn first_ecs_check_does_not_display_the_authorization_link() {
    let mut auth = slash_auth_state(&["aliyun"], SysomMenu::on_ecs(ecs_prepare()));
    assert!(apply_aliyun_prepare(&mut auth));
    let mut state = InlineState::default();
    state.auth.state = Some(auth);
    let mut output = Vec::new();
    crate::auth::prompt::render_current_auth_panel(&mut state, &mut output).unwrap();
    let rendered = String::from_utf8(output).unwrap();
    assert!(
        !rendered.contains("https://example.invalid/guide"),
        "{rendered}"
    );
    assert!(rendered.contains("Checking ECS RAM Role"), "{rendered}");
}

#[test]
fn core_registry_aliyun_add_waits_for_provider_id_before_prepare() {
    assert!(!should_apply_aliyun_prepare_on_provider_selection(
        AuthBackend::CoreRegistry
    ));
    assert!(should_apply_aliyun_prepare_after_field(
        AuthBackend::CoreRegistry,
        false,
        "aliyun",
        Some("provider_id"),
    ));
}

#[test]
fn active_run_aliyun_selection_can_prepare_without_provider_id_field() {
    assert!(should_apply_aliyun_prepare_on_provider_selection(
        AuthBackend::ActiveRun
    ));
    assert!(!should_apply_aliyun_prepare_after_field(
        AuthBackend::ActiveRun,
        false,
        "aliyun",
        Some("provider_id"),
    ));
}

#[test]
fn provider_change_discards_the_previous_observed_model() {
    let mut state = InlineState::default();
    state.personalization.foreground_model = Some("previous-provider-model".to_string());

    clear_observed_model_after_provider_change(&mut state);

    assert_eq!(state.personalization.foreground_model, None);
}

#[test]
fn deleting_the_active_provider_with_a_fallback_discards_the_observed_model() {
    let mut state = InlineState::default();
    state.personalization.foreground_model = Some("deleted-provider-model".to_string());
    let outcome = DeleteConfirmationOutcome::Deleted {
        provider_name: "deleted-provider".to_string(),
        needs_reselection: false,
        refresh_error: None,
    };

    clear_observed_model_after_provider_delete(&mut state, true, &outcome);

    assert_eq!(state.personalization.foreground_model, None);
}

#[test]
fn deleting_the_active_provider_without_a_fallback_discards_the_observed_model() {
    let mut state = InlineState::default();
    state.personalization.foreground_model = Some("deleted-provider-model".to_string());
    let outcome = DeleteConfirmationOutcome::Deleted {
        provider_name: "deleted-provider".to_string(),
        needs_reselection: true,
        refresh_error: None,
    };

    clear_observed_model_after_provider_delete(&mut state, true, &outcome);

    assert_eq!(state.personalization.foreground_model, None);
}

#[test]
fn cancelling_or_deleting_an_inactive_provider_keeps_the_observed_model() {
    let mut state = InlineState::default();
    state.personalization.foreground_model = Some("active-provider-model".to_string());

    clear_observed_model_after_provider_delete(
        &mut state,
        true,
        &DeleteConfirmationOutcome::Cancelled,
    );
    assert_eq!(
        state.personalization.foreground_model.as_deref(),
        Some("active-provider-model")
    );

    clear_observed_model_after_provider_delete(
        &mut state,
        false,
        &DeleteConfirmationOutcome::Deleted {
            provider_name: "inactive-provider".to_string(),
            needs_reselection: false,
            refresh_error: None,
        },
    );
    assert_eq!(
        state.personalization.foreground_model.as_deref(),
        Some("active-provider-model")
    );
}

#[test]
fn manual_aliyun_edit_does_not_apply_ecs_prepare() {
    let manual = ExistingProvider {
        name: "aliyun-manual".to_string(),
        provider_type: "aliyun".to_string(),
        label: "Aliyun Authentication".to_string(),
        model: "qwen3.7-plus".to_string(),
        is_active: true,
        editable: true,
        source: "user".to_string(),
        base_url: None,
        api_key_mask: None,
        access_key_id_mask: Some("••••".to_string()),
        access_key_secret_mask: Some("••••••".to_string()),
        security_token_mask: None,
        auth_source: None,
    };
    let ecs = ExistingProvider {
        auth_source: Some("ecs_ram_role".to_string()),
        access_key_id_mask: None,
        access_key_secret_mask: None,
        ..manual.clone()
    };

    assert!(!should_apply_aliyun_prepare_for_edit(&manual));
    assert!(should_apply_aliyun_prepare_for_edit(&ecs));
}

#[test]
fn ecs_aliyun_manual_fallback_clears_auth_source() {
    let ecs = ExistingProvider {
        name: "aliyun-ecs".to_string(),
        provider_type: "aliyun".to_string(),
        label: "Aliyun Authentication".to_string(),
        model: "qwen3.7-plus".to_string(),
        is_active: true,
        editable: true,
        source: "user".to_string(),
        base_url: None,
        api_key_mask: None,
        access_key_id_mask: None,
        access_key_secret_mask: None,
        security_token_mask: None,
        auth_source: Some("ecs_ram_role".to_string()),
    };
    let manual = ExistingProvider {
        auth_source: None,
        ..ecs.clone()
    };
    let mut ecs_values = HashMap::from([
        ("auth_source".to_string(), "ecs_ram_role".to_string()),
        ("access_key_id".to_string(), "manual-ak".to_string()),
        ("access_key_secret".to_string(), "manual-sk".to_string()),
        ("security_token".to_string(), "manual-token".to_string()),
    ]);
    let mut manual_values = ecs_values.clone();

    clear_ecs_auth_source_for_manual_aliyun_edit(&ecs, &mut ecs_values);
    clear_ecs_auth_source_for_manual_aliyun_edit(&manual, &mut manual_values);

    assert!(!ecs_values.contains_key("auth_source"));
    assert_eq!(
        ecs_values.get("access_key_id").map(String::as_str),
        Some("manual-ak")
    );
    assert_eq!(
        ecs_values.get("access_key_secret").map(String::as_str),
        Some("manual-sk")
    );
    assert_eq!(
        ecs_values.get("security_token").map(String::as_str),
        Some("manual-token")
    );
    assert_eq!(
        manual_values.get("auth_source").map(String::as_str),
        Some("ecs_ram_role")
    );
}

fn field(name: &str, label: &str, secret: bool) -> AuthFieldInfo {
    AuthFieldInfo {
        name: name.to_string(),
        label: label.to_string(),
        hint: None,
        secret,
        required: true,
        placeholder: None,
    }
}

/// An `/auth` edit already sitting on Base URL with the saved value pre-filled — the state a
/// user sees right before pressing Enter to keep it.
fn editing_base_url_state() -> InlineState {
    let mut template = template("openai_compat");
    template.fields = vec![
        field("provider_id", "Provider ID", false),
        field("base_url", "Base URL", false),
        field("model", "Model", false),
        field("api_key", "API Key", true),
    ];
    let mut auth = slash_auth_state(&[], SysomMenu::default());
    auth.providers = vec![template];
    auth.phase = AuthPhase::FillingField;
    auth.editing_provider_name = Some("qwen-prod".to_string());
    auth.collected_values = HashMap::from([
        ("provider_id".to_string(), "qwen-prod".to_string()),
        (
            "base_url".to_string(),
            "https://example.invalid/v1".to_string(),
        ),
        ("model".to_string(), "qwen3.7-plus".to_string()),
        (
            "api_key".to_string(),
            "\u{2022}\u{2022}\u{2022}".to_string(),
        ),
    ]);
    auth.current_field = 1;
    auth.field_input = "https://example.invalid/v1".to_string();
    let mut state = InlineState::default();
    state.auth.state = Some(auth);
    state
}

/// The event an empty Enter produces on a non-secret capture: the scoped capture id, not the
/// typed text, rides in `input`.
fn empty_submission(capture_id: &str) -> ShellEvent {
    let mut event = ShellEvent::user_input_intercepted("session", capture_id);
    event.component = Some("card".to_string());
    event.message = Some("question_submit_empty".to_string());
    event.input = Some(capture_id.to_string());
    event
}

fn relay_card_event(state: &mut InlineState, event: ShellEvent) -> String {
    let mut output = Vec::new();
    render_auth_card_actions(&[event], &adapter_without_registry(), state, &mut output, 0)
        .expect("relay card event");
    String::from_utf8(output).expect("utf8 panel output")
}

/// #1833: Enter on a pre-filled non-secret field kept the panel frozen, because the empty
/// submission never reached the auth dispatcher.
#[test]
fn empty_enter_keeps_the_prefilled_value_and_advances_the_field() {
    let mut state = editing_base_url_state();
    let capture_id = auth_capture_id(state.auth.state.as_ref().expect("auth state"));

    relay_card_event(&mut state, empty_submission(&capture_id));

    let auth = state.auth.state.as_ref().expect("auth state");
    assert_eq!(
        auth.collected_values.get("base_url").map(String::as_str),
        Some("https://example.invalid/v1")
    );
    assert_eq!(auth.current_field, 2);
    // The cursor moved to Model, so its saved value becomes the editable projection.
    assert_eq!(auth.field_input, "qwen3.7-plus");
}

/// The scoped capture id is the guard: an empty submission left over from the field the user
/// already passed must not push the live field forward a second time.
#[test]
fn a_stale_empty_submission_does_not_advance_the_live_field() {
    let mut state = editing_base_url_state();
    let stale_id = {
        let auth = state.auth.state.as_mut().expect("auth state");
        auth.current_field = 0;
        let stale = auth_capture_id(auth);
        auth.current_field = 1;
        stale
    };

    relay_card_event(&mut state, empty_submission(&stale_id));

    let auth = state.auth.state.as_ref().expect("auth state");
    assert_eq!(auth.current_field, 1);
    assert_eq!(auth.field_input, "https://example.invalid/v1");
}

/// The event ESC produces on a question capture: the scoped capture id rides in `input`.
fn cancel_event(capture_id: &str) -> ShellEvent {
    let mut event = ShellEvent::user_input_intercepted("session", capture_id);
    event.component = Some("card".to_string());
    event.message = Some("question_cancel".to_string());
    event.input = Some(capture_id.to_string());
    event
}

/// A brand-new `openai_compat` provider mid-form: Provider ID and Base URL are confirmed and the
/// cursor sits on Model.
fn new_provider_on_model_state() -> InlineState {
    let mut template = template("openai_compat");
    template.fields = vec![
        field("provider_id", "Provider ID", false),
        field("base_url", "Base URL", false),
        field("model", "Model", false),
    ];
    let mut auth = slash_auth_state(&[], SysomMenu::default());
    auth.providers = vec![template];
    auth.phase = AuthPhase::FillingField;
    auth.collected_values = HashMap::from([
        ("provider_id".to_string(), "qwen-prod".to_string()),
        (
            "base_url".to_string(),
            "https://example.invalid/v1".to_string(),
        ),
    ]);
    auth.current_field = 2;
    auth.load_current_field_input();
    let mut state = InlineState::default();
    state.auth.state = Some(auth);
    state
}

fn press_esc(state: &mut InlineState) -> String {
    let capture_id = auth_capture_id(state.auth.state.as_ref().expect("auth state"));
    relay_card_event(state, cancel_event(&capture_id))
}

fn press_ctrl_c(state: &mut InlineState) -> String {
    let capture_id = auth_capture_id(state.auth.state.as_ref().expect("auth state"));
    let mut event = cancel_event(&capture_id);
    event.message = Some("question_abort".to_string());
    relay_card_event(state, event)
}

/// Making ESC step back must not cost the user their interrupt: Ctrl+C arrives as a separate
/// `question_abort` and still abandons the whole form from any field.
#[test]
fn ctrl_c_mid_form_abandons_the_whole_flow() {
    let mut state = new_provider_on_model_state();
    let auth_id = state.auth.state.as_ref().expect("auth state").id.clone();

    let rendered = press_ctrl_c(&mut state);

    assert!(
        state.auth.state.is_none(),
        "Ctrl+C stepped back instead of abandoning the form"
    );
    assert!(rendered.contains("Auth cancelled"), "{rendered}");
    assert!(state.auth.completed_ids.contains(&auth_id));
}

/// #1760: ESC in the middle of the form abandoned every collected field. It now redraws the
/// previous prompt, and the flow stays pending.
#[test]
fn esc_on_a_middle_field_redraws_the_earlier_field_instead_of_cancelling() {
    let mut state = new_provider_on_model_state();

    let rendered = press_esc(&mut state);

    let auth = state.auth.state.as_ref().expect("auth flow still pending");
    assert_eq!(auth.current_field, 1);
    assert_eq!(auth.field_input, "https://example.invalid/v1");
    assert!(rendered.contains("Base URL"), "{rendered}");
    assert!(!rendered.contains("Auth cancelled"), "{rendered}");
    assert!(
        state.auth.completed_ids.is_empty(),
        "a step back must not mark the request answered"
    );
}

/// The first field steps out to the template picker, which is still a live panel — so the flow
/// is not finished and the id must stay open for the answer that follows.
#[test]
fn esc_on_the_first_field_returns_to_the_picker_without_cancelling() {
    let mut state = new_provider_on_model_state();
    {
        let auth = state.auth.state.as_mut().expect("auth state");
        auth.current_field = 0;
        auth.load_current_field_input();
    }

    let rendered = press_esc(&mut state);

    let auth = state.auth.state.as_ref().expect("auth flow still pending");
    assert_eq!(auth.phase, AuthPhase::SelectingProvider);
    assert!(!rendered.contains("Auth cancelled"), "{rendered}");
    assert!(state.auth.completed_ids.is_empty());
}

/// Only the ESC that finds no earlier step ends the flow, and that one still reports the
/// cancellation and closes the request out.
#[test]
fn a_second_esc_at_the_picker_ends_the_flow() {
    let mut state = new_provider_on_model_state();
    let auth_id = {
        let auth = state.auth.state.as_mut().expect("auth state");
        auth.phase = AuthPhase::SelectingProvider;
        auth.id.clone()
    };

    let rendered = press_esc(&mut state);

    assert!(state.auth.state.is_none(), "flow should be over");
    assert!(rendered.contains("Auth cancelled"), "{rendered}");
    assert!(state.auth.completed_ids.contains(&auth_id));
}

/// The scoped capture id guards the step back exactly as it guards a submission: an ESC left
/// over from a field the user already passed must not walk the live field backwards.
#[test]
fn a_stale_field_esc_does_not_move_the_live_field() {
    let mut state = new_provider_on_model_state();
    let stale_id = {
        let auth = state.auth.state.as_mut().expect("auth state");
        auth.current_field = 0;
        let stale = auth_capture_id(auth);
        auth.current_field = 2;
        stale
    };

    relay_card_event(&mut state, cancel_event(&stale_id));

    let auth = state.auth.state.as_ref().expect("auth flow still pending");
    assert_eq!(auth.current_field, 2);
    assert!(state.auth.completed_ids.is_empty());
}

/// Secret fields already worked: an empty Enter there is delivered as an empty `answer`.
#[test]
fn empty_enter_on_a_secret_field_still_keeps_the_masked_value() {
    let mut state = editing_base_url_state();
    {
        let auth = state.auth.state.as_mut().expect("auth state");
        auth.current_field = 3;
        auth.load_current_field_input();
        assert_eq!(auth.field_input, "\u{2022}\u{2022}\u{2022}");
    }
    let capture_id = auth_capture_id(state.auth.state.as_ref().expect("auth state"));
    let mut event = empty_submission(&capture_id);
    event.component = Some("card_secret".to_string());
    event.message = Some("answer".to_string());
    event.input = Some(String::new());

    relay_card_event(&mut state, event);

    // All fields collected: the submission is attempted and the fake adapter rejects it, so
    // the edit is restored instead of completed — with the mask intact for another try.
    let auth = state.auth.state.as_ref().expect("auth state");
    assert_eq!(
        auth.collected_values.get("api_key").map(String::as_str),
        Some("\u{2022}\u{2022}\u{2022}")
    );
}

#[test]
fn failed_activation_keeps_provider_panel_and_observed_model() {
    let mut state = ecs_state_with_saved_dashscope();
    state.personalization.foreground_model = Some("old-model".into());
    state.startup_auth.resolved = Some(true);
    let auth = state.auth.state.as_mut().unwrap();
    auth.phase = AuthPhase::ProviderAction { provider_idx: 0 };
    auth.existing_providers[0].is_active = false;
    auth.selected_provider = 0;
    let id = auth_capture_id(auth);
    let mut output = Vec::new();
    let result = handle_auth_answer(
        &adapter_without_registry(),
        &mut state,
        &id,
        "1",
        &mut output,
    );
    assert!(
        result.is_ok(),
        "recoverable activation failure escaped the auth panel: {result:?}"
    );
    let auth = state
        .auth
        .state
        .as_ref()
        .expect("provider panel remains active");
    assert_eq!(auth.phase, AuthPhase::ProviderAction { provider_idx: 0 });
    assert_eq!(auth.selected_provider, 0);
    assert!(!auth.existing_providers[0].is_active);
    assert_eq!(
        state.personalization.foreground_model.as_deref(),
        Some("old-model")
    );
    assert_eq!(state.startup_auth.resolved, Some(true));
    let output = String::from_utf8(output).unwrap();
    assert!(output.contains("Provider switch not confirmed"), "{output}");
    assert!(!output.contains("Provider switched"), "{output}");
}

#[test]
fn failed_activation_rearms_capture_and_accepts_fresh_retry() {
    let mut state = ecs_state_with_saved_dashscope();
    let auth = state.auth.state.as_mut().unwrap();
    auth.phase = AuthPhase::ProviderAction { provider_idx: 0 };
    auth.existing_providers[0].is_active = false;
    auth.selected_provider = 0;
    let first_id = auth_capture_id(auth);
    let mut first = empty_submission(&first_id);
    first.started_at_ms = Some(1);
    assert!(relay_card_event(&mut state, first).contains("Provider switch not confirmed"));
    let retry_id = auth_capture_id(state.auth.state.as_ref().unwrap());
    assert_ne!(
        retry_id, first_id,
        "failed submission must rearm raw input capture"
    );
    let mut stale = empty_submission(&first_id);
    stale.started_at_ms = Some(2);
    assert!(
        relay_card_event(&mut state, stale).is_empty(),
        "stale submission must not retry automatically"
    );
    assert_eq!(
        auth_capture_id(state.auth.state.as_ref().unwrap()),
        retry_id
    );
    let mut retry = empty_submission(&retry_id);
    retry.started_at_ms = Some(2);
    assert!(relay_card_event(&mut state, retry).contains("Provider switch not confirmed"));
    assert_ne!(
        auth_capture_id(state.auth.state.as_ref().unwrap()),
        retry_id,
        "fresh retry was swallowed by handled-card deduplication"
    );
}

#[test]
fn cancelling_auth_releases_only_the_run_waiting_for_its_control_request() {
    use crate::runtime::prelude::{
        AgentEvent, GovernanceDecision, GovernancePolicyDecision, GovernedEvent,
    };
    for (event_run, control_id, cancelled) in [
        ("run-1", "auth-init-retry-1", true),
        ("other-run", "auth-init-retry-1", false),
        ("run-1", "other-control", false),
    ] {
        let mut state = InlineState::default();
        let (mut active, _responses) =
            crate::agent::run::test_support::test_active_run_with_id("run-1");
        active.governed_events.push(GovernedEvent {
            event: AgentEvent::AuthRequired {
                run_id: event_run.into(),
                request_id: control_id.into(),
                reason: "missing credentials".into(),
                error_message: None,
                providers: Vec::new(),
            },
            decision: GovernanceDecision::Display,
            policy_decision: GovernancePolicyDecision::DisplayOnly,
            reason: "test".into(),
            display_text: "test".into(),
            auto_execute: false,
        });
        state.agent_run.active = Some(active);
        let mut auth = slash_auth_state(&["openai_compat"], SysomMenu::default());
        auth.backend = AuthBackend::ActiveRun;
        auth.request_id = "auth-init-retry-1".into();
        state.auth.state = Some(auth);

        super::cancel_auth_panel(&mut state, &mut Vec::new()).unwrap();

        assert!(state.auth.state.is_none());
        assert_eq!(state.agent_run.active.is_none(), cancelled);
        assert_eq!(state.agent_run.needs_prompt_after_run, cancelled);
    }
}

fn guide_management_state(saved: bool) -> InlineState {
    let mut state = InlineState::default();
    state.auth.host = crate::auth::host::AuthHost::Guide;
    let mut auth = slash_auth_state(&["aliyun"], SysomMenu::default());
    if saved {
        auth.existing_providers.push(saved_dashscope());
    }
    state.auth.state = Some(auth);
    state
}

fn record_unknown_write(state: &mut InlineState, kind: crate::runtime::guide::result::ActionKind) {
    let error = crate::auth::provider_management::AuthConfigureFailure {
        message: "owner receipt lost".into(),
        code: None,
        provider_updated: false,
        unconfirmed: true,
    };
    crate::auth::standalone::record_write_result(state, kind, &Err(error));
}

#[test]
fn guide_delete_is_held_while_an_earlier_delete_result_is_unconfirmed() {
    let mut state = guide_management_state(true);
    record_unknown_write(
        &mut state,
        crate::runtime::guide::result::ActionKind::Delete,
    );
    let auth = state.auth.state.as_mut().unwrap();
    auth.phase = AuthPhase::ConfirmDelete { provider_idx: 0 };
    auth.selected_provider = 1;
    let id = auth_capture_id(auth);
    let mut output = Vec::new();
    assert!(handle_auth_answer(
        &adapter_without_registry(),
        &mut state,
        &id,
        "",
        &mut output
    )
    .unwrap());
    let text = String::from_utf8(output).unwrap();
    assert!(text.contains("unconfirmed"), "{text}");
    let auth = state.auth.state.as_ref().unwrap();
    assert_eq!(
        auth.existing_providers.len(),
        1,
        "no delete may be submitted"
    );
    assert_eq!(auth.phase, AuthPhase::ConfirmDelete { provider_idx: 0 });
}

#[test]
fn guide_writes_stay_available_without_an_unconfirmed_result() {
    let mut state = guide_management_state(false);
    assert!(!state
        .auth
        .write_blocked(crate::runtime::guide::result::ActionKind::Delete));
    record_unknown_write(
        &mut state,
        crate::runtime::guide::result::ActionKind::Delete,
    );
    state.auth.host = crate::auth::host::AuthHost::Shell;
    assert!(
        !state
            .auth
            .write_blocked(crate::runtime::guide::result::ActionKind::Delete),
        "an ordinary /auth session keeps its own semantics"
    );
}

#[test]
fn guide_management_list_shows_the_held_writes_before_any_action() {
    let mut state = guide_management_state(false);
    record_unknown_write(
        &mut state,
        crate::runtime::guide::result::ActionKind::Configure,
    );
    let mut output = Vec::new();
    crate::auth::prompt::render_current_auth_panel(&mut state, &mut output).unwrap();
    let text = String::from_utf8(output).unwrap();
    assert!(text.contains("on hold"), "{text}");
}

fn submit_guide_configuration(reply: serde_json::Value) -> InlineState {
    let (dir, adapter) = registry_reply_adapter(reply);
    let mut state = guide_management_state(false);
    let mut auth = slash_auth_state(&["openai_compat"], SysomMenu::default());
    auth.phase = AuthPhase::FillingField;
    auth.providers[0].fields = vec![
        field("base_url", "Base URL", false),
        field("api_key", "API key", true),
    ];
    state.auth.state = Some(auth);
    for value in ["https://example.invalid/v1", "synthetic-key"] {
        let id = auth_capture_id(state.auth.state.as_ref().unwrap());
        assert!(super::handle_auth_input(&mut state, &id, value, &mut Vec::new()).unwrap());
        assert!(state.auth.guide_edited);
        assert!(handle_auth_answer(&adapter, &mut state, &id, value, &mut Vec::new()).unwrap());
    }
    let request = std::fs::read_to_string(dir.path().join("registry.sh.requests")).unwrap();
    let mut lines = request.lines();
    let sent: serde_json::Value = serde_json::from_str(lines.next().unwrap()).unwrap();
    assert_eq!(
        sent["params"]["values"]["base_url"],
        "https://example.invalid/v1"
    );
    assert!(lines.next().is_none());
    state
}

#[test]
fn coordinator_review_rejected_configuration_keeps_the_retry_draft_protected() {
    use crate::runtime::guide::result::ActionKind;

    for (code, held) in [("invalid_base_url", false), ("trial_preferences_io", true)] {
        let state = submit_guide_configuration(serde_json::json!({
            "success": false, "error": "synthetic rejection",
            "data": {"error_code": code, "provider_updated": false}
        }));
        let auth = state.auth.state.as_ref().unwrap();
        assert_eq!(auth.phase, AuthPhase::FillingField);
        assert_eq!(auth.current_field, auth.first_editable_field());
        assert_eq!(auth.field_input, "https://example.invalid/v1");
        assert!(!auth.collected_values.contains_key("api_key"));
        assert_eq!(state.auth.write_blocked(ActionKind::Configure), held);
        assert!(
            state.auth.guide_edited,
            "leaving the retry needs discard consent: {code}"
        );
    }
}

#[test]
fn coordinator_review_saved_configuration_ends_draft_even_if_session_save_failed() {
    use crate::runtime::guide::result::ActionKind;

    for partial in [false, true] {
        let state = submit_guide_configuration(if partial {
            serde_json::json!({"success": false, "error": "session save rejected",
                "data": {"error_code": "io_error", "provider_updated": true}})
        } else {
            serde_json::json!({"success": true, "data": {}})
        });
        assert!(state.auth.state.is_none());
        assert!(!state.auth.guide_edited && state.auth.guide_drafts.is_empty());
        assert!(!state.auth.write_blocked(ActionKind::Configure));
        let facts = state.auth.outcome.facts(ActionKind::Configure);
        assert_eq!(facts.committed, !partial);
        assert_eq!(facts.partial, partial);
    }
}

#[test]
fn coordinator_review_last_model_field_fits_with_usage_warning_at_40x16() {
    use crate::config::Language;
    use crate::runtime::prelude::RatatuiInlineRenderer;

    for (language, back, home, usage, cost) in [
        (
            Language::EnUs,
            "Esc back",
            "F2 home",
            "minimal chat request",
            "incur a charge",
        ),
        (
            Language::ZhCn,
            "Esc 返回",
            "F2 首页",
            "最小聊天请求",
            "产生费用",
        ),
    ] {
        let mut state = guide_management_state(false);
        state.language = language;
        let mut auth = slash_auth_state(&["openai_compat"], SysomMenu::default());
        auth.providers[0].label = "OpenAI Compatible".into();
        auth.providers[0].fields = vec![field("model", "Model", false)];
        auth.phase = AuthPhase::FillingField;
        auth.editing_provider_name = Some("existing".into());
        auth.field_input = "existing-model".into();
        auth.field_error = Some("A long validation detail needs space. ".repeat(12));
        state.auth.state = Some(auth);

        let renderer = RatatuiInlineRenderer::with_width(40).with_language(language);
        let mut output = Vec::new();
        crate::auth::prompt::render_auth_panel(&mut state, &mut output, &renderer, Some(16))
            .unwrap();
        let text = String::from_utf8(output).unwrap();
        assert!(text.lines().count() <= 15, "{language:?}: {text}");
        let compact = |text: &str| {
            text.chars()
                .filter(|ch| !ch.is_whitespace() && *ch != '│')
                .collect::<String>()
        };
        for marker in [
            "OpenAI Compatible",
            "> existing-model",
            back,
            home,
            "Ctrl-D",
            usage,
            cost,
        ] {
            assert!(
                compact(&text).contains(&compact(marker)),
                "{language:?} missed {marker:?}: {text}"
            );
        }
    }
}

#[test]
fn goal_acceptance_last_model_field_keeps_its_validation_error_visible() {
    use crate::config::Language;
    use crate::runtime::prelude::RatatuiInlineRenderer;

    for language in [Language::EnUs, Language::ZhCn] {
        for editing in [false, true] {
            let mut state = guide_management_state(false);
            state.language = language;
            let mut auth = slash_auth_state(&["openai_compat"], SysomMenu::default());
            auth.providers[0].label = "OpenAI Compatible".into();
            auth.providers[0].fields = vec![field("model", "Model", false)];
            auth.phase = AuthPhase::FillingField;
            auth.editing_provider_name = editing.then(|| "existing".into());
            auth.field_error = Some("MODEL_REQUIRED".into());
            state.auth.state = Some(auth);

            let renderer = RatatuiInlineRenderer::with_width(40).with_language(language);
            let mut output = Vec::new();
            crate::auth::prompt::render_auth_panel(&mut state, &mut output, &renderer, Some(16))
                .unwrap();
            let text = String::from_utf8(output).unwrap();
            assert!(text.lines().count() <= 15, "{language:?}: {text}");
            assert!(text.contains("MODEL_REQUIRED"), "{language:?}: {text}");
            assert!(text.contains("Esc") && text.contains("F2"), "{text}");
            let compact: String = text
                .chars()
                .filter(|character| !character.is_whitespace() && *character != '│')
                .collect();
            let warning = if language == Language::EnUs {
                "incuracharge"
            } else {
                "产生费用"
            };
            assert!(compact.contains(warning), "{text}");
        }
    }
}

#[test]
fn review_fix_configure_gate_retains_form_for_manual_and_ecs_sources() {
    use crate::runtime::guide::result::ActionKind;
    for source in [None, Some("ecs_ram_role")] {
        let mut state = guide_management_state(false);
        record_unknown_write(&mut state, ActionKind::Configure);
        let auth = state.auth.state.as_mut().unwrap();
        auth.phase = AuthPhase::FillingField;
        auth.collected_values
            .insert("model".into(), "draft-model".into());
        if let Some(source) = source {
            auth.collected_values
                .insert("auth_source".into(), source.into());
        }
        let mut output = Vec::new();
        super::send_auth_response(Some(&adapter_without_registry()), &mut state, &mut output)
            .unwrap();
        let auth = state
            .auth
            .state
            .as_ref()
            .expect("refusal must preserve return path");
        assert_eq!(auth.phase, AuthPhase::FillingField);
        assert_eq!(
            auth.collected_values.get("model").map(String::as_str),
            Some("draft-model")
        );
        assert!(state.auth.ecs.is_none(), "no ECS write worker may start");
        assert!(String::from_utf8(output)
            .unwrap()
            .contains("Change unconfirmed"));
    }
}

#[test]
fn review_fix_unknown_fact_immediately_holds_current_management_writes() {
    use crate::runtime::guide::result::ActionKind;
    let mut state = guide_management_state(false);
    record_unknown_write(&mut state, ActionKind::Configure);
    assert!(state.auth.write_blocked(ActionKind::Configure));
    crate::auth::standalone::record_write_result(&mut state, ActionKind::Configure, &Ok(()));
    assert!(
        state.auth.write_blocked(ActionKind::Configure),
        "reading/success cannot erase earlier unknown"
    );
}

#[test]
fn review_fix_delete_hold_allows_cancel_without_a_write() {
    let mut state = guide_management_state(true);
    record_unknown_write(
        &mut state,
        crate::runtime::guide::result::ActionKind::Delete,
    );
    let auth = state.auth.state.as_mut().unwrap();
    auth.phase = AuthPhase::ConfirmDelete { provider_idx: 0 };
    auth.selected_provider = 0;
    let id = auth_capture_id(auth);
    handle_auth_answer(
        &adapter_without_registry(),
        &mut state,
        &id,
        "",
        &mut Vec::new(),
    )
    .unwrap();
    let auth = state.auth.state.as_ref().unwrap();
    assert_eq!(auth.phase, AuthPhase::ProviderAction { provider_idx: 0 });
    assert_eq!(auth.existing_providers.len(), 1);
}

#[test]
fn guide_delete_success_lands_on_finish_and_return() {
    let mut state = guide_management_state(true);
    state.personalization.foreground_model = Some("deleted-provider-model".into());
    let auth = state.auth.state.as_mut().unwrap();
    auth.phase = AuthPhase::ManagingProviders;
    auth.existing_providers[0].name = "other".into();
    auth.existing_providers[0].is_active = false;
    let outcome = DeleteConfirmationOutcome::Deleted {
        provider_name: "deleted-provider".into(),
        needs_reselection: true,
        refresh_error: None,
    };
    crate::auth::delete_confirm::apply_delete_outcome(&mut state, true, &outcome);
    let auth = state.auth.state.as_ref().unwrap();
    assert_eq!(auth.phase, AuthPhase::ManagingProviders);
    assert_eq!(
        crate::auth::menu::hosted_entry(
            crate::auth::host::AuthHost::Guide,
            &auth.sysom,
            auth.existing_providers.len(),
            auth.selected_provider
        ),
        AuthManagementEntry::GuideExit,
        "the row that shifted into place must not receive the next Enter"
    );
    assert!(
        state
            .auth
            .outcome
            .facts(crate::runtime::guide::result::ActionKind::Delete)
            .committed
    );
    assert!(state.personalization.foreground_model.is_none());
}

#[test]
fn publish_fix_delete_refresh_failure_keeps_committed_fact_and_summary_reason() {
    use crate::runtime::guide::result::ActionKind;
    let mut state = guide_management_state(true);
    let outcome = DeleteConfirmationOutcome::Deleted {
        provider_name: "deleted-provider".into(),
        needs_reselection: true,
        refresh_error: Some("state read failed".into()),
    };
    crate::auth::delete_confirm::apply_delete_outcome(&mut state, true, &outcome);
    let facts = state.auth.outcome.facts(ActionKind::Delete);
    assert!(facts.committed && !facts.unknown && !facts.partial);
    assert!(!state.auth.write_blocked(ActionKind::Delete));
    let auth = state.auth.state.as_ref().unwrap();
    assert_eq!(
        crate::auth::menu::hosted_entry(
            crate::auth::host::AuthHost::Guide,
            &auth.sysom,
            auth.existing_providers.len(),
            auth.selected_provider,
        ),
        AuthManagementEntry::GuideExit,
    );
    let message = state.auth.outcome.message(state.i18n());
    assert!(message.contains("state read failed"), "{message}");
    assert!(message.contains("list refresh failed"), "{message}");
}
