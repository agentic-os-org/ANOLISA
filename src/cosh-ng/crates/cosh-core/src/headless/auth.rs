//! Startup authentication exchange for the headless runtime.

use std::io::Write;

use tokio::io::AsyncBufReadExt;

use crate::auth::request_validated_auth;
use crate::config::CoreConfig;
use crate::protocol::{AuthReason, OutputMessage};

pub(super) enum FirstUseAuth {
    Configured,
    OAuth { generation: u64, domain: String },
}

pub(super) async fn request_oauth<W: Write, R: AsyncBufReadExt + Unpin>(
    config: &mut CoreConfig,
    lines: &mut tokio::io::Lines<R>,
    writer: &mut W,
    buffered: &mut Vec<String>,
) -> Option<FirstUseAuth> {
    let request_id = format!("oauth-first-question-{}", uuid::Uuid::new_v4());
    let message = OutputMessage::auth_required(
        &request_id,
        AuthReason::NotConfigured,
        None,
        ["aliyun_oauth_browser", "cosh_configure_model"]
            .into_iter()
            .map(|id| crate::protocol::AuthProvider {
                id: id.into(),
                label: id.into(),
                description: None,
                description_zh_cn: None,
                fields: vec![],
                builtin_base_url: None,
                builtin_provider_type: "aliyun_oauth".into(),
                builtin_default_model: Some("auto".into()),
            })
            .collect(),
    );
    let Ok(message) = serde_json::to_string(&message) else {
        return None;
    };
    if writeln!(writer, "{message}").is_err() || writer.flush().is_err() {
        return None;
    }
    tokio::time::timeout(std::time::Duration::from_secs(600), async {
        let mut bytes = 0usize;
        while let Ok(Some(line)) = lines.next_line().await {
            match serde_json::from_str::<crate::protocol::InputMessage>(&line) {
                Ok(crate::protocol::InputMessage::ControlResponse { response })
                    if response.request_id == request_id =>
                {
                    if response.response.behavior.as_deref() == Some("deny") {
                        return None;
                    }
                    match response.response.provider_id.as_deref() {
                        Some("cosh_configure_model") => {
                            return request_auth(config, lines, writer, buffered)
                                .await
                                .map(|_| FirstUseAuth::Configured)
                        }
                        Some("aliyun_oauth") => {
                            let values = response.response.values.as_ref()?;
                            let generation = values.get("oauth_generation")?.parse::<u64>().ok()?;
                            let domain = values.get("oauth_domain")?;
                            let (current_generation, current_domain) = crate::auth::oauth::store()
                                .confirmed_login_binding(config.ai.active_provider.as_deref())
                                .ok()??;
                            return (generation > 0
                                && current_generation == generation
                                && &current_domain == domain)
                                .then_some(FirstUseAuth::OAuth {
                                    generation,
                                    domain: current_domain,
                                });
                        }
                        _ => return None,
                    }
                }
                Ok(crate::protocol::InputMessage::ControlRequest {
                    request: crate::protocol::ShellControlRequest::Interrupt,
                    ..
                }) => return None,
                Ok(crate::protocol::InputMessage::ControlRequest {
                    request:
                        crate::protocol::ShellControlRequest::Initialize {
                            protocol_version: Some(version),
                            ..
                        },
                    ..
                }) if version != crate::protocol::CONTROL_PROTOCOL_VERSION => {
                    buffered.push(line);
                    return None;
                }
                Ok(crate::protocol::InputMessage::ControlRequest {
                    request: crate::protocol::ShellControlRequest::Shutdown,
                    ..
                }) => {
                    buffered.push(line);
                    return None;
                }
                _ => {
                    bytes = bytes.saturating_add(line.len());
                    if bytes > 256 * 1024 || buffered.len() >= 128 {
                        return None;
                    }
                    buffered.push(line);
                }
            }
        }
        None
    })
    .await
    .ok()
    .flatten()
}

pub(super) fn defer_auth(args: &crate::cli::CliArgs) -> bool {
    args.headless
        && args.cosh_shell_transport
        && args.prompt.is_none()
        && !args.compact
        && !args.registry
        && !args.session_control
        && !args.execution_profile.is_brokered()
}

pub(crate) fn unconfigured_provider() -> Box<dyn crate::provider::ContentGenerator> {
    unconfigured_provider_for("ModelNotConfigured")
}

pub(crate) fn unconfigured_provider_for(
    code: &'static str,
) -> Box<dyn crate::provider::ContentGenerator> {
    Box::new(UnconfiguredProvider { code })
}

struct UnconfiguredProvider {
    code: &'static str,
}

#[cfg(test)]
pub(crate) mod tests;

#[async_trait::async_trait]
impl crate::provider::ContentGenerator for UnconfiguredProvider {
    async fn generate(
        &self,
        _: &[crate::provider::Message],
        _: &[crate::provider::ToolDeclaration],
        _: &crate::provider::GenerateConfig,
    ) -> Result<crate::provider::GenerateStream, String> {
        Err(self.code.to_string())
    }

    fn cancel(&self) {}
}

/// Requests credentials until they validate or the shell cancels the exchange.
pub(super) async fn request_auth<W, R>(
    config: &mut CoreConfig,
    lines: &mut tokio::io::Lines<R>,
    writer: &mut W,
    buffered: &mut Vec<String>,
) -> Option<Box<dyn crate::provider::ContentGenerator>>
where
    W: Write,
    R: AsyncBufReadExt + Unpin,
{
    let validated = request_validated_auth(
        config,
        lines,
        writer,
        "auth-init",
        AuthReason::NotConfigured,
        None,
        buffered,
    )
    .await?;

    *config = validated.candidate;

    if let Ok(json) = serde_json::to_string(&OutputMessage::system_status("auth_ok")) {
        let _ = writeln!(writer, "{json}");
        let _ = writer.flush();
    }

    Some(crate::create_provider(config))
}
