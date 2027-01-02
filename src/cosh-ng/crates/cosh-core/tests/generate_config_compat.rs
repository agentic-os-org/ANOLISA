//! Downstream construction contract of `GenerateConfig`.
//!
//! Providers outside this crate are configured with a struct literal that
//! names every public field. Adding a field breaks such a literal with E0063,
//! so this test compiles the literal without `..Default::default()` and must
//! keep passing; request-scoped inputs such as the retry context travel
//! through `RetryContext` instead.

use cosh_core::provider::{
    ContentGenerator, GenerateConfig, GenerateStream, Message, ToolDeclaration,
};

#[tokio::test]
async fn generate_config_keeps_its_five_public_fields() {
    let config = GenerateConfig {
        model: "m".to_string(),
        max_tokens: 64,
        temperature: Some(0.2),
        include_usage: false,
        extra_params: None,
    };
    assert_eq!(config.model, "m");

    struct Noop;
    #[async_trait::async_trait]
    impl ContentGenerator for Noop {
        async fn generate(
            &self,
            _messages: &[Message],
            _tools: &[ToolDeclaration],
            _config: &GenerateConfig,
        ) -> Result<GenerateStream, String> {
            Ok(Box::pin(futures::stream::empty()))
        }
        fn cancel(&self) {}
    }
    assert!(Noop.generate(&[], &[], &config).await.is_ok());
}
