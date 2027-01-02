//! Request-scoped trial selection leaves persisted provider configuration untouched.

use std::sync::Arc;

use tokio::sync::OnceCell;

use crate::auth::trial_policy::{self, ProviderIntent, TrialDecision};
use crate::config::CoreConfig;
use crate::core::{provider_access, CoshCore};
use crate::protocol::{ecs_trial::TrialIntent, EcsTrialContext};
use crate::provider::{
    ContentGenerator, DispatchState, GenerateConfig, GenerateEvent, GenerateStream, Message,
    ProviderFailure, ProviderFailureKind, RetryContext, ToolDeclaration,
};

#[derive(Debug, PartialEq, Eq)]
pub(super) enum Prepared {
    Existing,
    Trial,
    OAuthLogin,
}

#[cfg(test)]
tokio::task_local! {
    static TEST_NON_ECS: bool;
}

async fn non_ecs() -> Result<bool, &'static str> {
    #[cfg(test)]
    if let Ok(non_ecs) = TEST_NON_ECS.try_with(|value| *value) {
        return Ok(non_ecs);
    }
    crate::provider::sysom::detect_ecs_auth_challenge()
        .await
        .map(|identity| identity.is_none())
        .map_err(|error| error.code())
}

pub(super) async fn prepare(
    engine: &mut CoshCore,
    capable: bool,
    context: Option<EcsTrialContext>,
) -> Result<Prepared, &'static str> {
    let intent = ProviderIntent::from_env();
    if let crate::auth::oauth::SourceState::Unavailable(error) =
        crate::auth::oauth::effective(&engine.config)
    {
        engine.provider = crate::create_provider(&engine.config);
        return Err(error.code());
    }
    let oauth_selected = !matches!(
        crate::auth::oauth::effective(&engine.config),
        crate::auth::oauth::SourceState::NotSelected
    );
    let existing = oauth_selected
        || trial_policy::decide(&engine.config, &intent, false, false, false)
            == TrialDecision::Existing;
    let preference = if capable && !existing {
        tokio::task::spawn_blocking(crate::auth::trial_preferences::load)
            .await
            .unwrap_or(Err(crate::auth::trial_preferences::Error::Worker))
    } else {
        Ok(false)
    };
    let automatic = trial_policy::decide(
        &engine.config,
        &intent,
        context
            .as_ref()
            .is_some_and(|context| context.valid() && context.intent == TrialIntent::UserInitiated),
        true,
        true,
    );
    if capable
        && engine.client_capabilities.can_handle_oauth_first_use_v1
        && !oauth_selected
        && automatic == TrialDecision::EcsIdentity
        && engine.trial_identity_provider.is_none()
        && engine.config.resolve_provider().auth_source.as_deref() != Some("ecs_identity")
        && non_ecs().await?
    {
        return Ok(Prepared::OAuthLogin);
    }
    let result = apply_policy(
        engine,
        capable,
        context,
        &intent,
        preference.unwrap_or(false),
    );
    result.map_err(|code| {
        if matches!(code, "ModelNotConfigured" | "EcsTrialDisabled") {
            preference.err().map(|error| error.code()).unwrap_or(code)
        } else {
            code
        }
    })
}

fn apply_policy(
    engine: &mut CoshCore,
    capable: bool,
    context: Option<EcsTrialContext>,
    intent: &ProviderIntent,
    persistent_auto_use: bool,
) -> Result<Prepared, &'static str> {
    let was_trial =
        engine.trial_access.take().is_some() || engine.trial_identity_provider.is_some();
    let context = context.filter(|context| capable && context.valid());
    let resolved = engine.config.resolve_provider();
    let control_input = !engine.is_public_headless();
    let oauth = crate::auth::oauth::effective(&engine.config);
    if let crate::auth::oauth::SourceState::Unavailable(error) = oauth {
        engine.oauth_provider = None;
        engine.trial_identity_provider = None;
        engine.provider = crate::create_provider(&engine.config);
        return Err(error.code());
    }
    if oauth != crate::auth::oauth::SourceState::NotSelected {
        engine.trial_identity_provider = None;
        engine.model = resolved.model;
        engine.extra_params = resolved.extra_params;
        if oauth == crate::auth::oauth::SourceState::NeedsLogin {
            engine.oauth_provider = None;
            engine.provider = crate::create_provider(&engine.config);
            return Ok(
                if context
                    .as_ref()
                    .is_some_and(|context| context.intent == TrialIntent::UserInitiated)
                {
                    Prepared::OAuthLogin
                } else {
                    Prepared::Existing
                },
            );
        }
        if context.is_some() {
            let (generation, domain) = crate::auth::oauth::current_binding(&engine.config)
                .map_err(|error| error.code())?
                .ok_or("OAuthLoginRequired")?;
            let provider = engine
                .oauth_provider
                .as_ref()
                .filter(|(bound, previous_domain, _)| {
                    *bound == generation && previous_domain == &domain
                })
                .map(|(_, _, provider)| Arc::clone(provider))
                .unwrap_or_else(|| Arc::from(crate::create_provider(&engine.config)));
            if provider.auth_generation() != Some(generation)
                || provider.auth_domain() != Some(domain.as_str())
            {
                return Err("Cosh.OAuth.GenerationChanged");
            }
            engine.oauth_provider = Some((generation, domain, Arc::clone(&provider)));
            let (provider, access) = provider_access::wrap(provider, control_input);
            engine.provider = provider;
            engine.trial_access = Some(access);
            return Ok(Prepared::Trial);
        }
        engine.provider = crate::create_provider(&engine.config);
        return Ok(Prepared::Existing);
    }
    engine.oauth_provider = None;
    let decision = if capable {
        trial_policy::decide(
            &engine.config,
            intent,
            context
                .as_ref()
                .is_some_and(|context| context.intent == TrialIntent::UserInitiated),
            context
                .as_ref()
                .is_some_and(|context| context.auto_use_allowed),
            persistent_auto_use,
        )
    } else if resolved.auth_source.as_deref() == Some("ecs_identity") {
        engine.provider = super::auth::unconfigured_provider();
        return Err("EcsTrialInteractionRequired");
    } else {
        TrialDecision::Existing
    };
    match decision {
        TrialDecision::Existing => {
            if was_trial {
                engine.provider = crate::create_provider(&engine.config);
                engine.model = resolved.model;
                engine.extra_params = resolved.extra_params;
            }
            engine.trial_identity_provider = None;
            Ok(Prepared::Existing)
        }
        TrialDecision::Disabled => {
            let code = if context.as_ref().is_some_and(|context| {
                context.intent == TrialIntent::UserInitiated
                    && (!context.auto_use_allowed || !persistent_auto_use)
            }) {
                "EcsTrialDisabled"
            } else {
                "ModelNotConfigured"
            };
            engine.provider = super::auth::unconfigured_provider_for(code);
            Err(code)
        }
        TrialDecision::EcsIdentity => {
            let resolved = resolve_ecs_provider(&engine.config);
            engine.model = trial_policy::MODEL.to_string();
            engine.extra_params = resolved.extra_params;
            let endpoint = resolved.sysom_endpoint;
            let cached = engine
                .trial_identity_provider
                .as_ref()
                .filter(|(previous, _)| previous == &endpoint)
                .map(|(_, provider)| Arc::clone(provider));
            let provider = cached.unwrap_or_else(|| Arc::new(ecs_identity_provider(&endpoint)));
            engine.trial_identity_provider = Some((endpoint, Arc::clone(&provider)));
            let (provider, access) = provider_access::wrap(provider, control_input);
            engine.provider = provider;
            engine.trial_access = Some(access);
            Ok(Prepared::Trial)
        }
    }
}

fn resolve_ecs_provider(config: &CoreConfig) -> crate::config::ResolvedProvider {
    let selected_name = config.ai.active_provider.as_deref().or_else(|| {
        (config.ai.providers.len() == 1)
            .then(|| config.ai.providers.keys().next().map(String::as_str))
            .flatten()
    });
    selected_name.map_or_else(
        || config.resolve_provider(),
        |name| config.resolve_named_provider(name),
    )
}

pub(crate) fn ecs_auto_selected(config: &CoreConfig) -> bool {
    trial_policy::decide(config, &ProviderIntent::from_env(), true, true, true)
        == TrialDecision::EcsIdentity
        && matches!(
            crate::auth::oauth::effective(config),
            crate::auth::oauth::SourceState::NotSelected
        )
}

pub(crate) fn ecs_auto_compactor(config: &CoreConfig) -> Option<impl ContentGenerator> {
    ecs_auto_selected(config)
        .then(|| ecs_identity_provider(&resolve_ecs_provider(config).sysom_endpoint))
}

fn ecs_identity_provider(endpoint: &str) -> IdentifiedProvider {
    IdentifiedProvider {
        inner: Arc::new(
            crate::provider::sysom::SysomProvider::from_ecs_identity_with_admission(
                endpoint,
                Arc::new(|| crate::auth::trial_preferences::load().unwrap_or(false)),
            ),
        ),
        identified: OnceCell::new(),
    }
}

struct IdentifiedProvider {
    inner: Arc<dyn ContentGenerator>,
    identified: OnceCell<()>,
}

fn classify_identity_probe(
    result: Result<
        Option<crate::provider::sysom::EcsAuthChallenge>,
        crate::provider::sysom::ProbeError,
    >,
) -> Result<(), ProviderFailure> {
    let code = match result {
        Ok(Some(_)) => return Ok(()),
        Ok(None) => "EcsIdentityUnavailable",
        Err(error) => error.code(),
    };
    Err(ProviderFailure {
        code: code.to_string(),
        kind: ProviderFailureKind::Identity,
        dispatch: DispatchState::NotDispatched,
        request_id: None,
    })
}

#[async_trait::async_trait]
impl ContentGenerator for IdentifiedProvider {
    fn model_context_window(&self, model: &str) -> Option<u64> {
        self.inner.model_context_window(model)
    }

    async fn generate(
        &self,
        messages: &[Message],
        tools: &[ToolDeclaration],
        config: &GenerateConfig,
    ) -> Result<GenerateStream, String> {
        let identity = self
            .identified
            .get_or_try_init(|| async {
                classify_identity_probe(crate::provider::sysom::detect_ecs_auth_challenge().await)
            })
            .await;
        if let Err(failure) = identity {
            return Ok(Box::pin(futures::stream::iter(vec![
                GenerateEvent::ProviderFailure(failure),
            ])));
        }
        self.inner
            .generate_with_retry(messages, tools, config, &RetryContext::default())
            .await
    }

    async fn generate_with_retry(
        &self,
        messages: &[Message],
        tools: &[ToolDeclaration],
        config: &GenerateConfig,
        retry: &RetryContext,
    ) -> Result<GenerateStream, String> {
        let identity = self
            .identified
            .get_or_try_init(|| async {
                classify_identity_probe(crate::provider::sysom::detect_ecs_auth_challenge().await)
            })
            .await;
        if let Err(failure) = identity {
            return Ok(Box::pin(futures::stream::iter(vec![
                GenerateEvent::ProviderFailure(failure),
            ])));
        }
        self.inner
            .generate_with_retry(messages, tools, config, retry)
            .await
    }

    fn cancel(&self) {
        self.inner.cancel();
    }
}

#[cfg(test)]
mod tests {
    use std::sync::Arc;

    use crate::auth::trial_policy::ProviderIntent;
    use crate::config::CoreConfig;
    use crate::core::CoshCore;
    use crate::protocol::EcsTrialContext;
    use crate::provider::{mock::MockProvider, ContentGenerator};
    use crate::tool::ToolRegistry;

    fn context(allowed: bool) -> EcsTrialContext {
        serde_json::from_value(serde_json::json!({
            "schema_version":1,"shell_session_id":"shell-one",
            "intent":"user_initiated","auto_use_allowed":allowed
        }))
        .unwrap()
    }

    #[tokio::test]
    async fn ecs_auto_uses_the_service_context_window_for_an_active_run() {
        let mut core = CoshCore::new_legacy(
            CoreConfig::default(),
            Box::new(MockProvider::history_echo()),
            ToolRegistry::new(),
        );
        core.model = "auto".into();
        let messages = [crate::provider::Message::user(&"测".repeat(24_000))];

        async fn preflight(
            core: &CoshCore,
            messages: &[crate::provider::Message],
        ) -> Result<(), String> {
            crate::compaction::run_context_preflight(
                &mut crate::compaction::CompactionRuntime::default(),
                messages,
                core.provider.as_ref(),
                &core.model,
                &core.config,
                4_713,
                &crate::provider::RetryContext::default(),
                &mut Vec::new(),
            )
            .await
        }

        let error = preflight(&core, &messages).await.unwrap_err();
        assert!(error.starts_with("context_limit:"));
        assert_eq!(
            super::apply_policy(
                &mut core,
                true,
                Some(context(true)),
                &ProviderIntent::default(),
                true,
            ),
            Ok(super::Prepared::Trial)
        );
        let capability = crate::compaction::ModelCapability::resolve(
            &core.config.session.compaction,
            core.config.agent.session_token_limit,
            &core.model,
            Some(core.provider.as_ref()),
        );
        assert_eq!(capability.context_window, 1_000_000);
        assert_eq!(preflight(&core, &messages).await, Ok(()));

        core.config.session.compaction.model_context_window = Some(32_768);
        let error = preflight(&core, &messages).await.unwrap_err();
        assert!(error.starts_with("context_limit:"));
    }

    #[tokio::test]
    async fn non_ecs_first_use_is_independent_of_ecs_auto_preference() {
        let directory = tempfile::tempdir().unwrap();
        crate::auth::oauth::TEST_CONFIG_DIR
            .scope(
                directory.path().to_path_buf(),
                super::TEST_NON_ECS.scope(true, async {
                    let mut core = CoshCore::new_legacy(
                        CoreConfig::default(),
                        Box::new(MockProvider::history_echo()),
                        ToolRegistry::new(),
                    );
                    core.client_capabilities.can_handle_oauth_first_use_v1 = true;
                    assert_eq!(
                        super::prepare(&mut core, true, Some(context(false)))
                            .await
                            .unwrap(),
                        super::Prepared::OAuthLogin
                    );
                }),
            )
            .await;
    }

    #[tokio::test]
    async fn selected_oauth_bypasses_ecs_trial_even_with_automatic_access_disabled() {
        use crate::provider::sysom::oauth::contract::OAuthError;
        use crate::provider::sysom::oauth::store::{OAuthSecretBackend, OAuthStore};
        struct MemoryBackend;
        impl OAuthSecretBackend for MemoryBackend {
            fn set(&self, _: &str, _: &str) -> Result<(), OAuthError> {
                Ok(())
            }
            fn get(&self, _: &str) -> Result<Option<String>, OAuthError> {
                Ok(Some("fixture-refresh".into()))
            }
            fn delete(&self, _: &str) -> Result<(), OAuthError> {
                Ok(())
            }
        }
        let directory = tempfile::tempdir().unwrap();
        let backend = Arc::new(MemoryBackend);
        let store = OAuthStore::new(directory.path(), backend.clone());
        let client_id =
            crate::provider::sysom::oauth::contract::expected_client_id().unwrap_or("fixture-app");
        store
            .commit_login(
                &store.read_state().unwrap(),
                client_id,
                "fixture-refresh",
                None,
            )
            .unwrap();
        crate::auth::oauth::TEST_CONFIG_DIR
            .scope(
                directory.path().to_path_buf(),
                crate::auth::oauth::TEST_BACKEND.scope(backend, async {
                    let mut core = CoshCore::new_legacy(
                        CoreConfig::default(),
                        Box::new(MockProvider::history_echo()),
                        ToolRegistry::new(),
                    );
                    assert!(super::apply_policy(
                        &mut core,
                        true,
                        Some(context(false)),
                        &ProviderIntent::default(),
                        false
                    )
                    .is_ok());
                    assert_eq!(core.provider.auth_generation(), Some(1));
                    assert!(core.trial_identity_provider.is_none());
                }),
            )
            .await;
    }

    #[test]
    fn review_regression_disabled_auto_access_is_not_missing_model_configuration() {
        for identity_configured in [false, true] {
            for (allowed, persistent) in [(false, true), (true, false)] {
                let mut config = CoreConfig::default();
                if identity_configured {
                    config.ai.providers.insert(
                        "console".into(),
                        crate::config::ProviderConfig {
                            provider_type: Some("aliyun".into()),
                            auth_source: Some("ecs_identity".into()),
                            ..Default::default()
                        },
                    );
                }
                let mut core = CoshCore::new_legacy(
                    config,
                    Box::new(MockProvider::history_echo()),
                    ToolRegistry::new(),
                );
                assert_eq!(
                    super::apply_policy(
                        &mut core,
                        true,
                        Some(context(allowed)),
                        &ProviderIntent::default(),
                        persistent,
                    ),
                    Err("EcsTrialDisabled"),
                    "identity_configured={identity_configured}, allowed={allowed}, persistent={persistent}"
                );
                assert!(core.trial_access.is_none());
            }
        }
    }

    #[test]
    fn review_regression_missing_trial_context_still_reports_missing_configuration() {
        let mut core = CoshCore::new_legacy(
            CoreConfig::default(),
            Box::new(MockProvider::history_echo()),
            ToolRegistry::new(),
        );
        assert_eq!(
            super::apply_policy(&mut core, true, None, &ProviderIntent::default(), true),
            Err("ModelNotConfigured")
        );
    }

    #[test]
    fn review_regression_non_user_context_does_not_report_automatic_access_disabled() {
        for persistent in [false, true] {
            let mut core = CoshCore::new_legacy(
                CoreConfig::default(),
                Box::new(MockProvider::history_echo()),
                ToolRegistry::new(),
            );
            let mut request = context(false);
            request.intent = crate::protocol::ecs_trial::TrialIntent::InternalBestEffort;
            assert_eq!(
                super::apply_policy(
                    &mut core,
                    true,
                    Some(request),
                    &ProviderIntent::default(),
                    persistent
                ),
                Err("ModelNotConfigured")
            );
        }
    }

    #[test]
    fn review_regression_preference_read_error_remains_specific() {
        let _lock = crate::sls::tests::ENV_TEST_MUTEX
            .lock()
            .unwrap_or_else(|error| error.into_inner());
        let home = tempfile::tempdir().unwrap();
        let _home = crate::sls::tests::EnvVarGuard::set("HOME", home.path().to_str().unwrap());
        let directory = home.path().join(".copilot-shell/cosh");
        std::fs::create_dir_all(&directory).unwrap();
        std::fs::write(directory.join("preferences.toml"), "invalid = [").unwrap();
        let mut core = CoshCore::new_legacy(
            CoreConfig::default(),
            Box::new(MockProvider::history_echo()),
            ToolRegistry::new(),
        );
        let result = tokio::runtime::Builder::new_current_thread()
            .enable_all()
            .build()
            .unwrap()
            .block_on(
                super::TEST_NON_ECS
                    .scope(false, super::prepare(&mut core, true, Some(context(true)))),
            );
        assert_eq!(result, Err("trial_preferences_invalid"));
    }

    #[test]
    fn ecs_trial_selects_its_default_model_without_changing_configuration() {
        let mut core = CoshCore::new_legacy(
            CoreConfig::default(),
            Box::new(MockProvider::history_echo()),
            ToolRegistry::new(),
        );
        assert!(super::apply_policy(
            &mut core,
            true,
            Some(context(true)),
            &ProviderIntent::default(),
            true,
        )
        .is_ok());
        assert_eq!(core.model, "auto");
        assert_eq!(core.config.ai.active_model, None);
    }

    #[test]
    fn singleton_identity_provider_preserves_endpoint_and_params_with_fixed_model() {
        let endpoint = "https://sysom.cn-hangzhou.aliyuncs.com";
        let extra = serde_json::json!({"enable_thinking":false});
        let mut config = CoreConfig::default();
        config.ai.providers.insert(
            "trial".into(),
            crate::config::ProviderConfig {
                provider_type: Some("aliyun".into()),
                auth_source: Some("ecs_identity".into()),
                sysom_endpoint: Some(endpoint.into()),
                model: Some("selected-model".into()),
                extra_params: Some(extra.clone()),
                ..Default::default()
            },
        );
        let mut core = CoshCore::new_legacy(
            config,
            Box::new(MockProvider::history_echo()),
            ToolRegistry::new(),
        );
        assert_eq!(
            super::apply_policy(
                &mut core,
                true,
                Some(context(true)),
                &ProviderIntent::default(),
                true
            )
            .unwrap(),
            super::Prepared::Trial
        );
        assert_eq!(core.trial_identity_provider.as_ref().unwrap().0, endpoint);
        assert_eq!(core.model, "auto");
        assert_eq!(core.extra_params, Some(extra));
        assert_eq!(core.config.ai.active_provider, None);
        assert_eq!(core.config.user_ai.active_provider, None);
    }

    #[test]
    fn ecs_trial_ignores_an_explicit_model_override() {
        let mut config = CoreConfig::default();
        config.ai.active_model = Some("custom-model".to_string());
        let mut core = CoshCore::new_legacy(
            config,
            Box::new(MockProvider::history_echo()),
            ToolRegistry::new(),
        );
        assert!(super::apply_policy(
            &mut core,
            true,
            Some(context(true)),
            &ProviderIntent::default(),
            true,
        )
        .is_ok());
        assert_eq!(core.model, "auto");
    }

    #[test]
    fn ecs_trial_ignores_a_provider_model_override() {
        for name in ["default", "generic"] {
            let mut config = CoreConfig::default();
            config.ai.providers.insert(
                name.to_string(),
                crate::config::ProviderConfig {
                    model: Some("provider-model".to_string()),
                    ..Default::default()
                },
            );
            let mut core = CoshCore::new_legacy(
                config,
                Box::new(MockProvider::history_echo()),
                ToolRegistry::new(),
            );
            assert!(super::apply_policy(
                &mut core,
                true,
                Some(context(true)),
                &ProviderIntent::default(),
                true,
            )
            .is_ok());
            assert_eq!(core.model, "auto", "{name}");
        }
    }

    #[test]
    fn cached_identity_cannot_bypass_a_new_users_suppression() {
        let mut core = CoshCore::new_legacy(
            CoreConfig::default(),
            Box::new(MockProvider::history_echo()),
            ToolRegistry::new(),
        );
        let cached: Arc<dyn ContentGenerator> = Arc::new(MockProvider::history_echo());
        core.trial_identity_provider = Some((String::new(), cached.clone()));
        assert!(super::apply_policy(
            &mut core,
            true,
            Some(context(true)),
            &ProviderIntent::default(),
            true
        )
        .is_ok());
        assert!(core.trial_access.is_some());
        assert!(Arc::ptr_eq(
            &core.trial_identity_provider.as_ref().unwrap().1,
            &cached
        ));
        assert_eq!(
            super::apply_policy(
                &mut core,
                true,
                Some(context(false)),
                &ProviderIntent::default(),
                true
            )
            .unwrap_err(),
            "EcsTrialDisabled"
        );
        assert!(core.trial_access.is_none());
    }

    #[test]
    fn cached_identity_cannot_bypass_changed_persistent_preference() {
        let mut core = CoshCore::new_legacy(
            CoreConfig::default(),
            Box::new(MockProvider::history_echo()),
            ToolRegistry::new(),
        );
        core.trial_identity_provider =
            Some((String::new(), Arc::new(MockProvider::history_echo())));
        assert_eq!(
            super::apply_policy(
                &mut core,
                true,
                Some(context(true)),
                &ProviderIntent::default(),
                false
            )
            .unwrap_err(),
            "EcsTrialDisabled"
        );
        assert!(core.trial_access.is_none());
    }

    #[test]
    fn unavailable_or_rejected_metadata_never_becomes_activation_required() {
        use crate::provider::sysom::ProbeError;
        use crate::provider::{DispatchState, ProviderFailureKind};

        for (probe, code) in [
            (Ok(None), "EcsIdentityUnavailable"),
            (Err(ProbeError::AccessDenied), "metadata_access_denied"),
            (
                Err(ProbeError::InvalidResponse),
                "invalid_metadata_response",
            ),
            (Err(ProbeError::Timeout), "metadata_timeout"),
        ] {
            let failure = super::classify_identity_probe(probe).unwrap_err();
            assert_eq!(failure.code, code);
            assert_eq!(failure.kind, ProviderFailureKind::Identity);
            assert_eq!(failure.dispatch, DispatchState::NotDispatched);
            assert_eq!(failure.request_id, None);
        }
    }

    #[test]
    fn first_question_login_dispatches_once_and_rejects_history_or_concurrent_switch() {
        use super::super::{process_input_line, CliArgs, HeadlessExtensionRuntime, ProtocolState};
        use super::{GenerateConfig, GenerateEvent, GenerateStream, Message, ToolDeclaration};
        use crate::provider::sysom::oauth::{
            contract::OAuthError,
            store::{OAuthSecretBackend, OAuthStore},
        };
        use clap::Parser;
        use tokio::io::{AsyncBufReadExt, AsyncReadExt, AsyncWriteExt};
        struct MemoryBackend;
        impl OAuthSecretBackend for MemoryBackend {
            fn set(&self, _: &str, _: &str) -> Result<(), OAuthError> {
                Ok(())
            }
            fn get(&self, _: &str) -> Result<Option<String>, OAuthError> {
                Ok(Some("fixture-refresh".into()))
            }
            fn delete(&self, _: &str) -> Result<(), OAuthError> {
                Ok(())
            }
        }
        struct CapturingProvider {
            calls: std::sync::Mutex<Vec<Vec<Message>>>,
            domain: String,
            switch_before_admission: std::sync::Mutex<Option<(Arc<OAuthStore>, &'static str)>>,
        }
        #[async_trait::async_trait]
        impl ContentGenerator for CapturingProvider {
            async fn generate(
                &self,
                messages: &[Message],
                _: &[ToolDeclaration],
                _: &GenerateConfig,
            ) -> Result<GenerateStream, String> {
                self.calls.lock().unwrap().push(messages.to_vec());
                Ok(Box::pin(futures::stream::iter([
                    GenerateEvent::TextDelta("oauth-answer".into()),
                    GenerateEvent::MessageEnd,
                ])))
            }
            fn cancel(&self) {}
            fn auth_generation(&self) -> Option<u64> {
                Some(1)
            }
            fn auth_domain(&self) -> Option<&str> {
                if let Some((store, app)) = self.switch_before_admission.lock().unwrap().take() {
                    store
                        .commit_login(
                            &store.read_state().unwrap(),
                            app,
                            "replacement-fixture-refresh",
                            None,
                        )
                        .unwrap();
                }
                Some(&self.domain)
            }
        }
        let _lock = crate::sls::tests::ENV_TEST_MUTEX
            .lock()
            .unwrap_or_else(|error| error.into_inner());
        for (history, switched, other_model, legacy_shell, confirmed) in [
            (false, false, false, false, true),
            (true, false, false, false, true),
            (false, true, false, false, true),
            (false, false, true, false, true),
            (false, false, false, true, true),
            (false, false, false, false, false),
        ] {
            let home = tempfile::tempdir().unwrap();
            let _home = crate::sls::tests::EnvVarGuard::set("HOME", home.path().to_str().unwrap());
            let _installation = crate::sls::tests::EnvVarGuard::set(
                "COSH_INSTALLATION_ID_PATH",
                home.path().join("installation-id").to_str().unwrap(),
            );
            tokio::runtime::Builder::new_current_thread().enable_all().build().unwrap().block_on(async {
                let backend = Arc::new(MemoryBackend);
                let directory = home.path().join("isolated-oauth-state");
                std::fs::create_dir_all(&directory).unwrap();
                let store = Arc::new(OAuthStore::new(&directory, backend.clone()));
                let (root, mut runtime, mut engine) = super::super::live_state_tests::background_compaction_fixture();
                if !history { engine.messages.clear(); }
                engine.config.ai = Default::default();
                engine.config.user_ai = Default::default();
                engine.client_capabilities.can_handle_ecs_trial_v1 = true;
                engine.client_capabilities.can_handle_oauth_first_use_v1 = !legacy_shell;
                let app = crate::provider::sysom::oauth::contract::expected_client_id().unwrap_or("fixture-app");
                store.commit_login(&store.read_state().unwrap(), app, "fixture-refresh", other_model.then(|| "fixture".into())).unwrap();
                let state_file = directory.join(crate::provider::sysom::oauth::contract::state_file_name());
                let mut login_state: serde_json::Value =
                    serde_json::from_slice(&std::fs::read(&state_file).unwrap()).unwrap();
                if confirmed {
                    login_state["confirmed_account"] = serde_json::json!({"client_id":app,"account_id":"101123456"});
                }
                let login_state = serde_json::to_vec(&login_state).unwrap();
                let login = store.read_state().unwrap().active.unwrap();
                let domain = store.history_domain(&login.client_id, &login.slot).unwrap();
                std::fs::remove_file(&state_file).unwrap();
                let provider = Arc::new(CapturingProvider {
                    calls: std::sync::Mutex::new(Vec::new()),
                    domain: domain.clone(),
                    switch_before_admission: std::sync::Mutex::new(switched.then(|| (store.clone(), app))),
                });
                engine.oauth_provider = Some((1, domain.clone(), provider.clone()));
                let args = CliArgs::try_parse_from(["cosh-core", "--headless", "--bare", "--cosh-shell-transport"]).unwrap();
                let live = crate::registry::LiveExtensionRuntime::new(engine.extension_generation.clone(), false, false, None);
                let mut extensions = HeadlessExtensionRuntime { manager: None, live: &live };
                let mut protocol = ProtocolState::new(args.execution_profile);
                protocol.initialized = true;
                let (mut sender, input) = tokio::io::duplex(8192);
                let (writer, output) = tokio::io::duplex(65536);
                let mut writer = super::super::auth::tests::CapturingWriter(writer);
                let mut reader = tokio::io::BufReader::new(output);
                let mut lines = tokio::io::BufReader::new(input).lines();
                let mut request = serde_json::json!({"type":"user","message":{"role":"user","content":"FIRST_UNSENT_QUESTION"},"ecs_trial_context":{"schema_version":1,"shell_session_id":"fixture-shell","intent":"user_initiated","auto_use_allowed":true}});
                if legacy_shell {
                    request.as_object_mut().unwrap().remove("ecs_trial_context");
                }
                let line = request.to_string();
                let reply = async {
                    let mut event = String::new();
                    reader.read_line(&mut event).await.unwrap();
                    let event: serde_json::Value = serde_json::from_str(&event).unwrap();
                    if legacy_shell {
                        assert_eq!(event["error_code"], "ModelNotConfigured");
                        return event.to_string();
                    }
            assert_eq!(event["request"]["providers"][0]["id"], "aliyun_oauth_browser");
                    if other_model {
                        let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
                        let base = format!("http://{}/v1", listener.local_addr().unwrap());
                        let choice = serde_json::json!({"type":"control_response","response":{"subtype":"success","request_id":event["request_id"],"response":{"provider_id":"cosh_configure_model","persist":false}}});
                        sender.write_all(format!("{choice}\n").as_bytes()).await.unwrap();
                        let mut configure_line = String::new();
                        reader.read_line(&mut configure_line).await.unwrap();
                        let configure: serde_json::Value = serde_json::from_str(&configure_line).unwrap();
                        let response = serde_json::json!({"type":"control_response","response":{"subtype":"success","request_id":configure["request_id"],"response":{"provider_id":"fixture","provider_type":"openai_compat","values":{"base_url":base,"api_key":"synthetic-key","model":"fixture-model"},"persist":false}}});
                        sender.write_all(format!("{response}\n").as_bytes()).await.unwrap();
                        let (mut socket, _) = listener.accept().await.unwrap();
                        let mut request = [0u8; 4096];
                        assert!(socket.read(&mut request).await.unwrap() > 0);
                        std::fs::write(&state_file, &login_state).unwrap();
                        let body = r#"{"id":"fixture-model","object":"model"}"#;
                        socket.write_all(format!("HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{body}", body.len()).as_bytes()).await.unwrap();
                    } else {
                        std::fs::write(&state_file, &login_state).unwrap();
                        let response = serde_json::json!({"type":"control_response","response":{"subtype":"success","request_id":event["request_id"],"response":{"provider_id":"aliyun_oauth","values":{"oauth_generation":"1","oauth_domain":domain},"persist":false}}});
                        sender.write_all(format!("{response}\n").as_bytes()).await.unwrap();
                    }
                    let mut trailing = String::new();
                    reader.read_to_string(&mut trailing).await.unwrap();
                    trailing
                };
                let parent = crate::parent_watch::ParentWatch::spawn();
                let run = async {
                    process_input_line(&line, &mut engine, &mut lines, &mut writer, &args, &mut runtime, &mut extensions, &mut protocol, &parent).await;
                    drop(writer);
                };
                let ((), output) = crate::auth::oauth::TEST_CONFIG_DIR.scope(directory, crate::auth::oauth::TEST_BACKEND.scope(backend,
                    super::TEST_NON_ECS.scope(true, async { tokio::join!(run, reply) })
                )).await;
                let models = provider.calls.lock().unwrap();
                if legacy_shell {
                    assert!(models.is_empty());
                    assert!(output.contains("ModelNotConfigured"));
                    assert!(!state_file.exists());
                } else if !confirmed {
                    assert!(models.is_empty(), "an unconfirmed login must not receive the held question");
                    assert!(output.contains("AuthenticationCancelled"));
                } else if other_model {
                    assert!(models.is_empty(), "concurrent OAuth must not receive the explicit-model question");
                    assert!(output.contains("Cosh.OAuth.GenerationChanged"), "{output}");
                } else if switched {
                    assert_eq!(store.read_state().unwrap().active.unwrap().generation, 2);
                    assert!(output.contains("Cosh.OAuth.GenerationChanged"), "{output}");
                    assert!(models.is_empty(), "the competing login must not receive the held question");
                } else if history {
                    assert!(output.contains("Cosh.OAuth.GenerationChanged"), "{output}");
                    assert!(models.is_empty(), "old history must not be sent");
                } else {
                    assert!(output.contains("oauth-answer"), "{output}");
                    assert_eq!(models.len(), 1);
                    let payload = serde_json::to_string(&models[0]).unwrap();
                    assert!(payload.contains("FIRST_UNSENT_QUESTION"));
                    assert!(!payload.contains("historical-secret"));
                }
                drop(root);
            });
        }
    }
    #[test]
    fn ecs_builtin_activation_updates_live_model_without_replaying_a_question() {
        use super::super::{process_input_line, CliArgs, HeadlessExtensionRuntime, ProtocolState};
        use clap::Parser;
        use tokio::io::AsyncBufReadExt;

        let _lock = crate::sls::tests::ENV_TEST_MUTEX
            .lock()
            .unwrap_or_else(|error| error.into_inner());
        for (resumed, fail_save) in [(false, false), (true, false), (false, true)] {
            let home = tempfile::tempdir().unwrap();
            let _home = crate::sls::tests::EnvVarGuard::set("HOME", home.path().to_str().unwrap());
            tokio::runtime::Builder::new_current_thread().enable_all().build().unwrap().block_on(async {
            let (root, mut runtime, mut engine) =
                super::super::live_state_tests::background_compaction_fixture();
            engine.config.ai.active_provider = Some("mine".into());
            engine.config.ai.providers.insert("mine".into(),crate::config::ProviderConfig {
                provider_type: Some("mock".into()), model: Some("own-model".into()), ..Default::default()
            });
            engine.config.user_ai = engine.config.ai.clone();
            engine.model = "own-model".into();
            if resumed {
                engine.config.ai = Default::default();
                engine.config.user_ai = Default::default();
                engine.set_session_resumed(true);
                engine.model = "resumed-trial-model".into();
            }
            let expected_model = "auto";
            let configured_model_before = engine.config.ai.active_model.clone();
            let messages_before = serde_json::to_value(&engine.messages).unwrap();
            runtime.persist(&engine).unwrap();
            if fail_save {
                runtime.record.generation += 1;
            }
            let args = CliArgs::try_parse_from(["cosh-core","--headless","--bare","--cosh-shell-transport"]).unwrap();
            let live = crate::registry::LiveExtensionRuntime::new(engine.extension_generation.clone(),false,false,None);
            let mut manager = crate::extension::ExtensionManager::new_isolated(
                home.path().to_path_buf(), Some(home.path().join("extensions")), Some(home.path().join("system-extensions")));
            let mut extensions = HeadlessExtensionRuntime { manager: Some(&mut manager), live: &live };
            let mut protocol = ProtocolState::new(args.execution_profile);
            let mut lines = tokio::io::BufReader::new(&b""[..]).lines();
            let mut output = Vec::new();
            let line = serde_json::json!({"type":"registry_request","request_id":"switch-trial","domain":"auth","action":"activate_trial","params":null}).to_string();
            crate::registry::TEST_ECS_PROBE.scope((Ok(true),Arc::new(std::sync::atomic::AtomicUsize::new(0))),async {
                let state_line = serde_json::json!({"type":"registry_request","request_id":"trial-state","domain":"auth","action":"state","params":{"probe_ecs_trial":true}}).to_string();
                process_input_line(&state_line,&mut engine,&mut lines,&mut output,&args,&mut runtime,&mut extensions,&mut protocol,&crate::parent_watch::ParentWatch::spawn()).await;
                let response: serde_json::Value = serde_json::from_slice(output.strip_suffix(b"\n").unwrap_or(&output)).unwrap();
                assert_eq!(response["data"]["ecs_trial"]["model"],expected_model);
                assert_eq!(engine.config.ai.active_model,configured_model_before);
                output.clear();
                process_input_line(&line,&mut engine,&mut lines,&mut output,&args,&mut runtime,&mut extensions,&mut protocol,&crate::parent_watch::ParentWatch::spawn()).await;
            }).await;
            let events: Vec<serde_json::Value> = String::from_utf8(output).unwrap().lines().map(|line|serde_json::from_str(line).unwrap()).collect();
            if fail_save {
                let response = events.iter().find(|event| event["type"] == "registry_response").unwrap();
                assert_eq!(response["success"],false,"{response}");
                assert_eq!(response["data"]["provider_updated"],true,"{response}");
                assert!(response["error"].as_str().unwrap().contains("session model could not be saved"));
                assert_eq!(engine.model,expected_model);
                return;
            }
            assert!(events.iter().any(|event|event["type"]=="registry_response" && event["success"]==true),"{events:?}");
            assert_eq!(engine.model,expected_model);
            assert_eq!(serde_json::to_value(&engine.messages).unwrap(),messages_before);
            assert!(!events.iter().any(|event|matches!(event["type"].as_str(),Some("assistant"|"result"|"control_request"))));
            let saved = runtime.store.as_ref().unwrap().load(&runtime.record.session_id).unwrap();
            assert_eq!(saved.model, expected_model, "activation must persist before the next question");
            let shutdown = serde_json::json!({"type":"control_request","request_id":"shutdown","request":{"subtype":"shutdown"}}).to_string();
            process_input_line(&shutdown,&mut engine,&mut lines,&mut Vec::new(),&args,&mut runtime,&mut extensions,&mut protocol,&crate::parent_watch::ParentWatch::spawn()).await;
            let session_id = runtime.record.session_id.to_string();
            let mut resume_config = engine.config.clone();
            resume_config.session.persist_dir = root.path().join("sessions").to_str().unwrap().into();
            drop(runtime);
            drop(engine);
            let args = CliArgs::try_parse_from(["cosh-core","--headless","--bare","--cosh-shell-transport",
                "--workspace",root.path().to_str().unwrap(),"--resume",&session_id]).unwrap();
            let mut runtime = super::super::SessionRuntime::initialize(&args,&resume_config).unwrap();
            runtime.finalize_model(&resume_config.resolve_provider().model,false);
            let mut engine = CoshCore::new_legacy(resume_config,Box::new(MockProvider::history_echo()),ToolRegistry::new());
            engine.model = runtime.record.model.clone();
            engine.set_session_resumed(runtime.resumed);
            super::apply_policy(&mut engine,true,Some(context(true)),&ProviderIntent::default(),true).unwrap();
            assert_eq!(engine.model,expected_model);
        });
        }
    }

    #[tokio::test]
    async fn trial_normalizes_legacy_session_and_cli_models_to_auto() {
        use super::super::{CliArgs, SessionRuntime};
        use clap::Parser;

        for (saved_model, configured_model, cli_model) in [
            ("custom-model", None, None),
            ("qwen-max", None, None),
            ("custom-model", Some("configured-model"), None),
            ("custom-model", Some("configured-model"), Some("cli-model")),
        ] {
            let (root, mut runtime, mut engine) =
                super::super::live_state_tests::background_compaction_fixture();
            assert_eq!(
                super::apply_policy(
                    &mut engine,
                    true,
                    Some(context(true)),
                    &ProviderIntent::default(),
                    true,
                )
                .unwrap(),
                super::Prepared::Trial
            );
            engine.model = saved_model.to_string();
            runtime.persist(&engine).unwrap();
            let session_id = runtime.record.session_id.to_string();
            drop(runtime);
            drop(engine);

            let mut resume_args = vec![
                "cosh-core",
                "--headless",
                "--bare",
                "--cosh-shell-transport",
                "--workspace",
                root.path().to_str().unwrap(),
                "--resume",
                &session_id,
            ];
            if let Some(model) = cli_model {
                resume_args.extend(["--model", model]);
            }
            let args = CliArgs::try_parse_from(resume_args).unwrap();
            let mut config = CoreConfig::default();
            config.session.persist_dir = root.path().join("sessions").to_str().unwrap().into();
            config.ai.active_model = cli_model.or(configured_model).map(str::to_string);
            let mut runtime = SessionRuntime::initialize(&args, &config).unwrap();
            assert_eq!(runtime.record.model, saved_model);
            runtime.finalize_model(&config.resolve_provider().model, args.model.is_some());
            let mut engine = CoshCore::new_legacy(
                config,
                Box::new(MockProvider::history_echo()),
                ToolRegistry::new(),
            );
            engine.session_id = session_id;
            engine.set_session_resumed(runtime.resumed);
            engine.model = runtime.record.model.clone();
            for _ in 0..2 {
                assert_eq!(
                    super::apply_policy(
                        &mut engine,
                        true,
                        Some(context(true)),
                        &ProviderIntent::default(),
                        true,
                    )
                    .unwrap(),
                    super::Prepared::Trial
                );
                assert_eq!(engine.model, "auto");
            }
            assert_eq!(engine.config.user_ai.active_model, None);
            runtime.persist(&engine).unwrap();
            let saved = runtime
                .store
                .as_ref()
                .unwrap()
                .load(&runtime.record.session_id)
                .unwrap();
            assert_eq!(saved.model, "auto");
        }
    }

    #[test]
    fn trial_model_switch_cannot_change_automatic_access() {
        use super::super::{process_input_line, CliArgs, HeadlessExtensionRuntime, ProtocolState};
        use clap::Parser;
        use tokio::io::AsyncBufReadExt;

        struct ProviderEnvironment(Vec<(&'static str, Option<std::ffi::OsString>)>);

        impl Drop for ProviderEnvironment {
            fn drop(&mut self) {
                for (key, value) in &self.0 {
                    match value {
                        Some(value) => std::env::set_var(key, value),
                        None => std::env::remove_var(key),
                    }
                }
            }
        }

        let _lock = crate::sls::tests::ENV_TEST_MUTEX
            .lock()
            .unwrap_or_else(|error| error.into_inner());
        let provider_env = [
            "COSH_AI_PROVIDER",
            "OPENAI_BASE_URL",
            "COSH_SYSOM_ENDPOINT",
            "COSH_SYSOM_VPC_PROXY_HOST",
            "DASHSCOPE_API_KEY",
            "OPENAI_API_KEY",
            "ALIBABA_CLOUD_ACCESS_KEY_ID",
            "ALIBABA_CLOUD_ACCESS_KEY_SECRET",
            "ALIBABA_CLOUD_SECURITY_TOKEN",
        ];
        let expected_environment = provider_env.map(|key| (key, std::env::var_os(key)));
        let environment = ProviderEnvironment(expected_environment.to_vec());
        for key in provider_env {
            std::env::remove_var(key);
        }
        tokio::runtime::Builder::new_current_thread()
            .enable_all()
            .build()
            .unwrap()
            .block_on(async {
                for (model, already_trial) in [
                    ("custom-model", false),
                    ("qwen-max", false),
                    ("custom-model", true),
                ] {
                    let (_root, mut runtime, mut engine) =
                        super::super::live_state_tests::background_compaction_fixture();
                    let args = CliArgs::try_parse_from([
                        "cosh-core",
                        "--headless",
                        "--bare",
                        "--cosh-shell-transport",
                    ])
                    .unwrap();
                    let live = crate::registry::LiveExtensionRuntime::new(
                        engine.extension_generation.clone(),
                        false,
                        false,
                        None,
                    );
                    let mut extensions = HeadlessExtensionRuntime {
                        manager: None,
                        live: &live,
                    };
                    let mut protocol = ProtocolState::new(args.execution_profile);
                    let mut lines = tokio::io::BufReader::new(&b""[..]).lines();
                    let mut output = Vec::new();
                    let context = || {
                        serde_json::from_value(serde_json::json!({
                            "schema_version":1,"shell_session_id":"model-switch-test",
                            "intent":"user_initiated","auto_use_allowed":true
                        }))
                        .unwrap()
                    };
                    if already_trial {
                        assert_eq!(
                            super::apply_policy(
                                &mut engine,
                                true,
                                Some(context()),
                                &ProviderIntent::default(),
                                true
                            )
                            .unwrap(),
                            super::Prepared::Trial
                        );
                    }
                    let line =
                        serde_json::json!({"type":"control_request","request_id":"model-switch",
            "request":{"subtype":"switch_model","model":model}})
                        .to_string();
                    process_input_line(
                        &line,
                        &mut engine,
                        &mut lines,
                        &mut output,
                        &args,
                        &mut runtime,
                        &mut extensions,
                        &mut protocol,
                        &crate::parent_watch::ParentWatch::spawn(),
                    )
                    .await;
                    if already_trial {
                        assert!(engine.config.ai.active_model.is_none());
                        assert!(String::from_utf8_lossy(&output).contains("EcsTrialModelFixed"));
                    } else {
                        assert_eq!(engine.config.ai.active_model.as_deref(), Some(model));
                    }
                    for _ in 0..2 {
                        assert_eq!(
                            super::apply_policy(
                                &mut engine,
                                true,
                                Some(context()),
                                &ProviderIntent::default(),
                                true
                            )
                            .unwrap(),
                            super::Prepared::Trial
                        );
                        assert_eq!(engine.model, "auto");
                    }
                    assert_eq!(engine.config.user_ai.active_model, None);
                    engine.config.ai.active_provider = Some("custom".into());
                    engine.config.ai.providers.insert(
                        "custom".into(),
                        crate::config::ProviderConfig {
                            provider_type: Some("mock".into()),
                            ..Default::default()
                        },
                    );
                    output.clear();
                    process_input_line(
                        &line,
                        &mut engine,
                        &mut lines,
                        &mut output,
                        &args,
                        &mut runtime,
                        &mut extensions,
                        &mut protocol,
                        &crate::parent_watch::ParentWatch::spawn(),
                    )
                    .await;
                    assert_eq!(engine.model, model);
                    assert!(String::from_utf8_lossy(&output).contains("model_switched"));
                    assert_eq!(
                        super::apply_policy(
                            &mut engine,
                            true,
                            Some(context()),
                            &ProviderIntent::default(),
                            true
                        )
                        .unwrap(),
                        super::Prepared::Existing
                    );
                    assert_eq!(engine.model, model);
                }
            });
        drop(environment);
        for (key, expected) in expected_environment {
            assert_eq!(std::env::var_os(key), expected, "{key}");
        }
    }
}
