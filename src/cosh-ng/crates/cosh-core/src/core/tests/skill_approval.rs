use std::path::{Path, PathBuf};
use std::sync::Arc;

use tokio::io::{AsyncBufReadExt, BufReader};

use crate::config::{ApprovalMode, CoreConfig};
use crate::core::CoshCore;
use crate::protocol::ClientControlCapabilities;
use crate::provider::mock::MockProvider;
use crate::provider::GenerateEvent;
use crate::skill::SkillManager;
use crate::state::TEST_STATE_LOCK;
use crate::tool::ToolRegistry;

struct EnvGuard(Option<std::ffi::OsString>);

impl EnvGuard {
    fn set(path: &Path) -> Self {
        let previous = std::env::var_os("COSH_STATES_DIR");
        std::env::set_var("COSH_STATES_DIR", path);
        Self(previous)
    }
}

impl Drop for EnvGuard {
    fn drop(&mut self) {
        if let Some(previous) = &self.0 {
            std::env::set_var("COSH_STATES_DIR", previous);
        } else {
            std::env::remove_var("COSH_STATES_DIR");
        }
    }
}

struct SkillFixture {
    _env: EnvGuard,
    _lock: std::sync::MutexGuard<'static, ()>,
    project: tempfile::TempDir,
    _states: tempfile::TempDir,
    manager: Arc<SkillManager>,
    skill_path: PathBuf,
}

impl SkillFixture {
    #[allow(clippy::await_holding_lock)]
    async fn new(body: &str) -> Self {
        let lock = TEST_STATE_LOCK.lock().unwrap();
        let project = tempfile::tempdir().unwrap();
        let states = tempfile::tempdir().unwrap();
        let env = EnvGuard::set(states.path());
        let skill_dir = project.path().join(".copilot-shell/skills/demo");
        std::fs::create_dir_all(&skill_dir).unwrap();
        let skill_path = skill_dir.join("SKILL.md");
        std::fs::write(
            &skill_path,
            format!("---\nname: demo\ndescription: Demo\n---\n\n{body}\n"),
        )
        .unwrap();
        let manager = SkillManager::new_isolated(
            project.path().to_path_buf(),
            vec![],
            Some(PathBuf::from("/nonexistent-user")),
            Some(PathBuf::from("/nonexistent-system")),
        );
        manager.refresh().await;
        Self {
            _env: env,
            _lock: lock,
            project,
            _states: states,
            manager,
            skill_path,
        }
    }

    fn core(&self, mode: ApprovalMode) -> CoshCore {
        let mut config = CoreConfig::default();
        config.agent.approval_mode = mode;
        let tools = ToolRegistry::with_defaults(Arc::clone(&self.manager));
        let mut core = CoshCore::new_legacy(config, Box::new(skill_provider()), tools);
        core.project_root = self.project.path().to_path_buf();
        core.client_capabilities = ClientControlCapabilities {
            can_handle_can_use_tool: true,
            ..ClientControlCapabilities::default()
        };
        core
    }

    async fn replace_body(&self, body: &str) {
        std::fs::write(
            &self.skill_path,
            format!("---\nname: demo\ndescription: Demo\n---\n\n{body}\n"),
        )
        .unwrap();
        self.manager.refresh().await;
    }
}

fn skill_provider() -> MockProvider {
    MockProvider::new(vec![
        vec![
            GenerateEvent::ToolCallStart {
                index: 0,
                id: "call-1".to_string(),
                name: "skill".to_string(),
            },
            GenerateEvent::ToolCallDelta {
                index: 0,
                arguments_delta: r#"{"action":"invoke","name":"demo"}"#.to_string(),
            },
            GenerateEvent::ToolCallEnd { index: 0 },
            GenerateEvent::MessageEnd,
        ],
        vec![
            GenerateEvent::TextDelta("Done.".to_string()),
            GenerateEvent::MessageEnd,
        ],
    ])
}

fn decision(behavior: &str) -> String {
    format!(
        r#"{{"type":"control_response","response":{{"subtype":"success","request_id":"req-0","response":{{"behavior":"{behavior}"}}}}}}"#
    )
}

fn tool_messages(core: &CoshCore) -> String {
    core.messages
        .iter()
        .filter(|message| message.role == "tool")
        .map(|message| message.content.as_text())
        .collect::<Vec<_>>()
        .join("\n")
}

#[tokio::test]
async fn approval_persists_for_unchanged_content_even_after_trust_bypasses() {
    let fixture = SkillFixture::new("FIRST-USE-SECRET").await;
    let mut first = fixture.core(ApprovalMode::Trust);
    first.config.agent.allowed_tools.insert("skill".to_string());
    let allow = decision("allow_always");
    let mut reader = BufReader::new(allow.as_bytes()).lines();
    let mut output = Vec::new();
    first
        .handle_user_message("load demo", &mut reader, &mut output)
        .await
        .unwrap();
    let protocol = String::from_utf8(output).unwrap();
    assert!(
        protocol.contains(r#""subtype":"can_use_tool""#),
        "{protocol}"
    );
    assert!(
        protocol.contains(r#""hook_requires_approval":true"#),
        "{protocol}"
    );
    assert!(protocol.contains(r#""_skill_approval""#), "{protocol}");
    assert!(protocol.contains("FIRST-USE-SECRET"), "{protocol}");
    assert!(tool_messages(&first).contains("FIRST-USE-SECRET"));
    assert!(tool_messages(&first).contains("<<<SKILL_CONTENT_BEGIN:"));

    let mut second = fixture.core(ApprovalMode::Auto);
    let mut reader = BufReader::new(&b""[..]).lines();
    let mut output = Vec::new();
    second
        .handle_user_message("load demo again", &mut reader, &mut output)
        .await
        .unwrap();
    let protocol = String::from_utf8(output).unwrap();
    assert!(
        !protocol.contains(r#""subtype":"can_use_tool""#),
        "{protocol}"
    );
    assert!(tool_messages(&second).contains("FIRST-USE-SECRET"));
}

#[tokio::test]
async fn allow_once_does_not_persist_trust_across_core_instances() {
    let fixture = SkillFixture::new("ONCE-SECRET").await;
    let mut first = fixture.core(ApprovalMode::Auto);
    let allow = decision("allow");
    let mut reader = BufReader::new(allow.as_bytes()).lines();
    let mut output = Vec::new();
    first
        .handle_user_message("load demo once", &mut reader, &mut output)
        .await
        .unwrap();
    assert!(tool_messages(&first).contains("ONCE-SECRET"));
    let skill = fixture.manager.load("demo").await.unwrap();
    assert!(crate::skill::approval::requires_approval(&skill));

    let mut second = fixture.core(ApprovalMode::Auto);
    let deny = decision("deny");
    let mut reader = BufReader::new(deny.as_bytes()).lines();
    let mut output = Vec::new();
    second
        .handle_user_message("load demo in a new core", &mut reader, &mut output)
        .await
        .unwrap();
    let protocol = String::from_utf8(output).unwrap();
    assert!(
        protocol.contains(r#""subtype":"can_use_tool""#),
        "{protocol}"
    );
    let results = tool_messages(&second);
    assert!(results.contains("denied"), "{results}");
    assert!(!results.contains("ONCE-SECRET"), "{results}");
}

#[tokio::test]
async fn denied_first_use_neither_loads_nor_persists_trust() {
    let fixture = SkillFixture::new("DENIED-SECRET").await;
    let mut core = fixture.core(ApprovalMode::Auto);
    let deny = decision("deny");
    let mut reader = BufReader::new(deny.as_bytes()).lines();
    let mut output = Vec::new();
    core.handle_user_message("load demo", &mut reader, &mut output)
        .await
        .unwrap();
    let results = tool_messages(&core);
    assert!(results.contains("denied"), "{results}");
    assert!(!results.contains("DENIED-SECRET"), "{results}");
    let skill = fixture.manager.load("demo").await.unwrap();
    assert!(crate::skill::approval::requires_approval(&skill));
}

#[tokio::test]
async fn changed_content_requires_a_new_approval() {
    let fixture = SkillFixture::new("OLD-SECRET").await;
    let mut first = fixture.core(ApprovalMode::Auto);
    let allow_always = decision("allow_always");
    let mut reader = BufReader::new(allow_always.as_bytes()).lines();
    let mut output = Vec::new();
    first
        .handle_user_message("load demo", &mut reader, &mut output)
        .await
        .unwrap();
    assert!(tool_messages(&first).contains("OLD-SECRET"));

    fixture.replace_body("NEW-SECRET").await;
    let mut second = fixture.core(ApprovalMode::Auto);
    let deny = decision("deny");
    let mut reader = BufReader::new(deny.as_bytes()).lines();
    let mut output = Vec::new();
    second
        .handle_user_message("load changed demo", &mut reader, &mut output)
        .await
        .unwrap();
    let protocol = String::from_utf8(output).unwrap();
    assert!(
        protocol.contains(r#""subtype":"can_use_tool""#),
        "{protocol}"
    );
    assert!(protocol.contains("NEW-SECRET"), "{protocol}");
    let results = tool_messages(&second);
    assert!(results.contains("denied"), "{results}");
    assert!(!results.contains("NEW-SECRET"), "{results}");
}

#[tokio::test]
async fn missing_approval_capability_fails_closed_without_loading() {
    let fixture = SkillFixture::new("HEADLESS-SECRET").await;
    let mut core = fixture.core(ApprovalMode::Auto);
    core.client_capabilities = ClientControlCapabilities::default();
    let mut reader = BufReader::new(&b""[..]).lines();
    let mut output = Vec::new();
    let error = core
        .handle_user_message("load demo", &mut reader, &mut output)
        .await
        .expect_err("unavailable approval must fail the turn");
    assert!(error.contains("interactive approval client"), "{error}");
    let protocol = String::from_utf8(output).unwrap();
    assert!(
        !protocol.contains(r#""subtype":"can_use_tool""#),
        "{protocol}"
    );
    let results = tool_messages(&core);
    assert!(
        results.contains("skill approval is unavailable"),
        "{results}"
    );
    assert!(!results.contains("HEADLESS-SECRET"), "{results}");
}
