use std::io::{self, Write};
use std::path::PathBuf;
use std::sync::Arc;

use tokio::io::{AsyncBufReadExt, BufReader};

use crate::brokered_profile::{
    verify_task_only_runtime_tools, verify_workspace_checkpoint_runtime_tools,
    verify_workspace_write_runtime_tools, BrokeredCapabilityProfileIdentity,
};
use crate::cli::CliArgs;
use crate::compaction::{ContextBudget, ModelCapability};
#[cfg(test)]
use crate::config::ApprovalMode;
use crate::config::CoreConfig;
use crate::core::{AgentTurnOutcome, CoshCore};
use crate::extension::{
    ExtensionManager, RuntimeGeneration, RuntimeSnapshot, RuntimeSnapshotBuilder,
};
use crate::metrics::TurnMetrics;
use crate::protocol::{
    InputMessage, OutputMessage, ShellControlRequest, BROKERED_CHECKPOINT_CONTROL_PROTOCOL_VERSION,
    BROKERED_CONTROL_PROTOCOL_VERSION, BROKERED_WORKSPACE_WRITE_CONTROL_PROTOCOL_VERSION,
    CONTROL_PROTOCOL_VERSION,
};
use crate::session::{
    PersistedSession, ProviderSessionId, SessionError, SessionLock, SessionStore,
};
use crate::sls;
use crate::tool::SessionWorkspace;

pub(crate) mod auth;
#[cfg(test)]
mod live_state_tests;
pub(crate) mod public;
mod trial;
pub(crate) use trial::ecs_auto_compactor;

use auth::request_auth;

/// Exit code for a session that lost the JSONL control transport.
///
/// The Shell owns recovery: it already replaces a missing terminal result when
/// the child exits non-zero, and stderr carries the reason. Staying alive on a
/// transport we cannot write to would only reproduce the #1994 hang.
const EXIT_CONTROL_TRANSPORT_FAILURE: i32 = 74;
const EXIT_PROTOCOL_MISMATCH: i32 = 65;
const EXIT_TURN_FAILURE: i32 = 1;
const EXIT_PARENT_LOST: i32 = 75;

pub async fn run(
    args: &CliArgs,
    mut config: CoreConfig,
    project_root: PathBuf,
    workspace: SessionWorkspace,
) -> Result<i32, String> {
    apply_cli_overrides(args, &mut config);
    let parent_watch = crate::parent_watch::ParentWatch::spawn();

    let stdout = io::stdout();
    let mut writer = io::BufWriter::new(stdout.lock());
    let mut session = match SessionRuntime::initialize(args, &config) {
        Ok(session) => session,
        Err(error) => {
            emit_session_error(&mut writer, args.resume.as_deref(), &error);
            return Ok(0);
        }
    };

    // Build and validate the complete runtime before authentication so invalid
    // tool selections fail without entering the interactive auth protocol.
    // Use the workspace passed from the shell host (e.g. cosh-shell) so tools
    // such as MCP filesystem servers resolve the user's project root, not the
    // cosh-core process cwd. The helper absolutizes relative paths and treats
    // empty --workspace "" as missing.
    let mut ext_manager = if args.execution_profile.is_brokered() {
        None
    } else {
        Some(ExtensionManager::new(project_root.clone()))
    };
    if !args.bare {
        if let Some(manager) = ext_manager.as_mut() {
            manager.refresh();
        }
    }
    let snapshot = if args.execution_profile.is_brokered() {
        let tools = match args.execution_profile {
            crate::cli::ExecutionProfile::GatewayBrokeredCheckpointV1 => {
                crate::tool::ToolRegistry::gateway_brokered_checkpoint_v1()
            }
            crate::cli::ExecutionProfile::GatewayBrokeredWorkspaceWriteV1 => {
                crate::tool::ToolRegistry::gateway_brokered_workspace_write_v1()
            }
            crate::cli::ExecutionProfile::GatewayBrokeredV1 => {
                crate::tool::ToolRegistry::gateway_brokered_v1()
            }
            crate::cli::ExecutionProfile::Legacy => {
                unreachable!("brokered snapshot branch excludes legacy execution")
            }
            crate::cli::ExecutionProfile::PublicHeadlessV1 => {
                unreachable!("public headless uses its own closed snapshot")
            }
        };
        RuntimeSnapshot::bootstrap(
            RuntimeGeneration::healthy(
                0,
                match args.execution_profile {
                    crate::cli::ExecutionProfile::GatewayBrokeredCheckpointV1 => {
                        "gateway-brokered-checkpoint-v1"
                    }
                    crate::cli::ExecutionProfile::GatewayBrokeredWorkspaceWriteV1 => {
                        "gateway-brokered-workspace-write-v1"
                    }
                    crate::cli::ExecutionProfile::GatewayBrokeredV1 => {
                        // Preserve the private v3 runtime projection byte-for-byte.
                        "gateway-brokered-v1"
                    }
                    crate::cli::ExecutionProfile::Legacy => {
                        unreachable!("brokered snapshot branch excludes legacy execution")
                    }
                    crate::cli::ExecutionProfile::PublicHeadlessV1 => {
                        unreachable!("public headless uses its own closed snapshot")
                    }
                },
            ),
            Arc::new(tools),
        )
    } else {
        let Some(manager) = ext_manager.as_mut() else {
            unreachable!("legacy profile always constructs its extension manager");
        };
        let generation_id = (|| -> Result<u64, crate::extension::state::ExtensionStateError> {
            let lock = manager.lock_store()?;
            crate::extension::state::publish_next_generation(None, &lock)
        })()
        .unwrap_or_else(|error| {
            tracing::error!(code = %error.code(), "failed to persist extension generation: {error}");
            1
        });
        RuntimeSnapshotBuilder::new(manager, &config, project_root.clone(), generation_id)
            .with_shell_evidence(args.enable_shell_evidence_tool)
            .with_skill_loading(!args.bare)
            .with_tool_selection(args.tools.as_deref())
            .with_workspace_file_tools(!workspace.openat2_unavailable())
            .build()
            .await
    };
    if let Some(diagnostic) = snapshot
        .diagnostics
        .iter()
        .find(|diagnostic| diagnostic.code == "tool_selection_invalid")
    {
        let error = diagnostic.message.clone();
        snapshot.mcp.shutdown().await;
        let message = OutputMessage::result_error_with_code(
            session.record.session_id.as_str(),
            &error,
            Some("InvalidToolSelection"),
        );
        if let Ok(json) = serde_json::to_string(&message) {
            let _ = writeln!(writer, "{json}");
            let _ = writer.flush();
        }
        eprintln!("[cosh-core] {error}");
        return Ok(2);
    }
    for diagnostic in &snapshot.diagnostics {
        tracing::warn!(code = %diagnostic.code, "{}", diagnostic.message);
    }

    let stdin = BufReader::new(tokio::io::stdin());
    let mut lines = stdin.lines();

    // --- Auth check: if no API key, request auth from Shell ---
    let mut buffered_lines: Vec<String> = Vec::new();
    let provider = if auth::defer_auth(args) && crate::needs_auth(&config) {
        auth::unconfigured_provider()
    } else if crate::needs_auth(&config) {
        match request_auth(&mut config, &mut lines, &mut writer, &mut buffered_lines).await {
            Some(p) => p,
            None => {
                // Auth failed/cancelled, use mock provider
                Box::new(crate::provider::mock::MockProvider::text_only(
                    "Authentication required. Please configure API key via environment variable or config.toml.",
                )) as Box<dyn crate::provider::ContentGenerator>
            }
        }
    } else {
        crate::create_provider(&config)
    };

    let resolved = config.resolve_provider();
    let extra_params = resolved.extra_params.clone();
    session.finalize_model(&resolved.model, args.model.is_some());

    tracing::debug!(
        generation = snapshot.generation.id,
        declared_agents = snapshot.agents.list().len(),
        executable_agents = 0,
        "loaded extension runtime snapshot"
    );
    let workspace_file_tools = !workspace.openat2_unavailable();
    let mut engine = CoshCore::new_with_snapshot_and_session_id(
        config,
        provider,
        snapshot,
        session.record.session_id.to_string(),
        project_root,
        workspace,
        args.execution_profile,
    );
    engine.set_session_resumed(session.resumed);
    let live_extension_runtime = crate::registry::LiveExtensionRuntime::new(
        engine.extension_generation.clone(),
        !args.execution_profile.is_brokered() && args.enable_shell_evidence_tool,
        !args.execution_profile.is_brokered() && !args.bare,
        (!args.execution_profile.is_brokered())
            .then(|| args.tools.clone())
            .flatten(),
    )
    .with_workspace_file_tools(workspace_file_tools);
    engine.extra_params = extra_params;
    session.restore_context(&mut engine);
    if !session.record.model.is_empty() {
        engine.model = session.record.model.clone();
    }
    if let Some(ref prompt) = args.prompt {
        engine.use_one_shot_approval_timeout();
        if !session.resumable() {
            engine.emit(
                &mut writer,
                &OutputMessage::system_init(
                    &engine.session_id,
                    &engine.model,
                    engine.tool_names(),
                    false,
                ),
            );
        }
        // A one-shot prompt is a complete session, so it runs the same
        // SessionStart lifecycle as a persistent `initialize`. Only the
        // Shell-owned transport suppresses it, matching the rule in
        // `process_input_line`.
        if !args.cosh_shell_transport {
            fire_session_start_hooks(&mut engine, &mut writer).await;
        }
        let start = std::time::Instant::now();
        let turn_result = engine
            .handle_user_message(prompt, &mut lines, &mut writer)
            .await;
        let persist_result = session.persist(&engine);
        let upload_handle = match combine_turn_and_persist(turn_result, persist_result) {
            Ok(()) => {
                let duration = start.elapsed();
                let result_msg = successful_turn_result(&engine.session_id, duration);
                // Emit the result before awaiting telemetry so a stalled
                // metadata probe does not delay the visible turn result.
                session.recommend_auto_compaction(&mut engine, &mut writer);
                engine.emit(&mut writer, &result_msg);
                sls::emit(&engine.build_sls_record(duration)).await
            }
            Err(failure) => {
                let err_msg = failure.output_message(&engine.session_id);
                // Emit the error result before awaiting telemetry so a stalled
                // metadata probe does not delay the visible turn result.
                engine.emit(&mut writer, &err_msg);
                sls::emit(&engine.build_sls_record(start.elapsed())).await
            }
        };
        let turn_exit_code = if engine.approval_timed_out() {
            EXIT_TURN_FAILURE
        } else {
            0
        };
        let transport_failed = engine.control_transport_failure().is_some()
            || engine.emit_transport_failure().is_some();
        engine.shutdown_extension_runtime().await;
        // Await the standalone upload handle with a 1-second grace period
        // reserved for the POST itself. The region probe (also bounded, see
        // `metadata_probe_deadline`) already completed before this handle was
        // returned, so the upload budget is not consumed by discovery. Telemetry
        // is best-effort and a slow or unreachable network must not delay the
        // CLI exit.
        if let Some(handle) = upload_handle {
            let _ = tokio::time::timeout(std::time::Duration::from_secs(1), handle).await;
        }
        return Ok(if transport_failed {
            EXIT_CONTROL_TRANSPORT_FAILURE
        } else {
            turn_exit_code
        });
    }

    let mut extensions = HeadlessExtensionRuntime {
        manager: ext_manager.as_mut(),
        live: &live_extension_runtime,
    };
    let mut protocol = ProtocolState::new(args.execution_profile);

    // Replay any lines that were buffered during the auth wait
    for buffered_line in buffered_lines {
        match process_input_line(
            &buffered_line,
            &mut engine,
            &mut lines,
            &mut writer,
            args,
            &mut session,
            &mut extensions,
            &mut protocol,
            &parent_watch,
        )
        .await
        {
            InputLineResult::Continue => {}
            InputLineResult::Shutdown => {
                engine.shutdown_extension_runtime().await;
                return Ok(0);
            }
            InputLineResult::InvalidJson => {
                engine.shutdown_extension_runtime().await;
                return Ok(1);
            }
            InputLineResult::ProtocolMismatch => {
                engine.shutdown_extension_runtime().await;
                return Ok(EXIT_PROTOCOL_MISMATCH);
            }
            InputLineResult::ParentLost => {
                // The aborted turn is deliberately not persisted: the shell is
                // gone and the dropped future can leave unpaired tool calls,
                // which would corrupt transcript replay on the next session.
                crate::core::emit_fatal_diagnostic(
                    &mut std::io::stderr().lock(),
                    "parent process lost; agent turn cancelled",
                );
                engine.shutdown_extension_runtime().await;
                return Ok(EXIT_PARENT_LOST);
            }
        }
        if engine.control_transport_failure().is_some() || engine.emit_transport_failure().is_some()
        {
            engine.shutdown_extension_runtime().await;
            return Ok(EXIT_CONTROL_TRANSPORT_FAILURE);
        }
    }

    loop {
        let line = if let Some(line) = protocol.pending_input.pop_front() {
            line
        } else {
            match lines.next_line().await {
                Ok(Some(line)) => line,
                _ => break,
            }
        };
        let line = line.trim().to_string();
        if line.is_empty() {
            continue;
        }

        match process_input_line(
            &line,
            &mut engine,
            &mut lines,
            &mut writer,
            args,
            &mut session,
            &mut extensions,
            &mut protocol,
            &parent_watch,
        )
        .await
        {
            InputLineResult::Continue => {}
            InputLineResult::Shutdown => {
                engine.shutdown_extension_runtime().await;
                return Ok(0);
            }
            InputLineResult::InvalidJson => {
                engine.shutdown_extension_runtime().await;
                return Ok(1);
            }
            InputLineResult::ProtocolMismatch => {
                engine.shutdown_extension_runtime().await;
                return Ok(EXIT_PROTOCOL_MISMATCH);
            }
            InputLineResult::ParentLost => {
                // The aborted turn is deliberately not persisted: the shell is
                // gone and the dropped future can leave unpaired tool calls,
                // which would corrupt transcript replay on the next session.
                crate::core::emit_fatal_diagnostic(
                    &mut std::io::stderr().lock(),
                    "parent process lost; agent turn cancelled",
                );
                engine.shutdown_extension_runtime().await;
                return Ok(EXIT_PARENT_LOST);
            }
        }
        // Checked after every line, not only after a turn: once the transport
        // is gone the process can neither answer nor be answered.
        if engine.control_transport_failure().is_some() || engine.emit_transport_failure().is_some()
        {
            engine.shutdown_extension_runtime().await;
            return Ok(EXIT_CONTROL_TRANSPORT_FAILURE);
        }
    }
    engine.shutdown_extension_runtime().await;
    Ok(0)
}

/// Runs the `SessionStart` hooks and surfaces their notifications and context.
async fn fire_session_start_hooks<W: Write>(engine: &mut CoshCore, writer: &mut W) {
    let cwd_str = engine.cwd().to_string_lossy().to_string();
    let ss_result = engine
        .hook_system
        .fire_session_start(&engine.session_id, &cwd_str)
        .await;
    engine
        .audit
        .record_session_hook_decision("session_start", "observed");
    for n in &ss_result.notifications {
        engine.emit(
            writer,
            &OutputMessage::hook_notification(
                &n.hook_name,
                &n.message,
                None,
                n.decision.as_deref(),
            ),
        );
    }
    if let Some(ref ctx) = ss_result.additional_context {
        engine
            .messages
            .push(crate::provider::Message::system(&format!(
                "[Hook context] {ctx}"
            )));
    }
}

enum InputLineResult {
    Continue,
    Shutdown,
    InvalidJson,
    ProtocolMismatch,
    ParentLost,
}

struct ProtocolState {
    profile: crate::cli::ExecutionProfile,
    initialized: bool,
    pending_input: std::collections::VecDeque<String>,
    trial_preference_notice_shown: bool,
}

impl ProtocolState {
    fn new(profile: crate::cli::ExecutionProfile) -> Self {
        Self {
            profile,
            initialized: false,
            pending_input: std::collections::VecDeque::new(),
            trial_preference_notice_shown: false,
        }
    }
}

fn negotiate_profile(
    profile: crate::cli::ExecutionProfile,
    protocol_version: Option<u32>,
    requested_profile: Option<&str>,
    requested_capability_profile: Option<&BrokeredCapabilityProfileIdentity>,
    runtime_tools: &[String],
) -> Result<(), String> {
    if profile.is_brokered() {
        let expected_version = brokered_protocol_version(profile);
        if protocol_version != Some(expected_version) {
            return Err(format!(
                "gateway brokered profile requires exact control protocol version {expected_version}"
            ));
        }
        if requested_profile != Some(profile.wire_name()) {
            return Err(format!(
                "gateway brokered profile requires exact execution_profile {}",
                profile.wire_name()
            ));
        }
        let requested_capability_profile = requested_capability_profile.ok_or_else(|| {
            "gateway brokered profile requires a capability_profile identity".to_string()
        })?;
        match profile {
            crate::cli::ExecutionProfile::GatewayBrokeredCheckpointV1 => {
                requested_capability_profile
                    .verify_workspace_checkpoint_v1()
                    .map_err(str::to_owned)?;
                verify_workspace_checkpoint_runtime_tools(runtime_tools).map_err(str::to_owned)?;
            }
            crate::cli::ExecutionProfile::GatewayBrokeredWorkspaceWriteV1 => {
                requested_capability_profile
                    .verify_workspace_write_v1()
                    .map_err(str::to_owned)?;
                verify_workspace_write_runtime_tools(runtime_tools).map_err(str::to_owned)?;
            }
            crate::cli::ExecutionProfile::GatewayBrokeredV1 => {
                requested_capability_profile
                    .verify_task_only_v1()
                    .map_err(str::to_owned)?;
                verify_task_only_runtime_tools(runtime_tools).map_err(str::to_owned)?;
            }
            crate::cli::ExecutionProfile::Legacy => {
                unreachable!("brokered negotiation excludes legacy execution")
            }
            crate::cli::ExecutionProfile::PublicHeadlessV1 => {
                unreachable!("public headless does not use legacy control negotiation")
            }
        }
        return Ok(());
    }

    if protocol_version.is_some_and(|version| version != CONTROL_PROTOCOL_VERSION) {
        return Err(format!(
            "unsupported control protocol version {}; expected exact version {CONTROL_PROTOCOL_VERSION}",
            protocol_version.unwrap_or_default()
        ));
    }
    if requested_profile.is_some_and(|requested| requested != profile.wire_name()) {
        return Err(format!(
            "legacy launch profile cannot acknowledge execution_profile {}",
            requested_profile.unwrap_or_default()
        ));
    }
    Ok(())
}

fn brokered_protocol_version(profile: crate::cli::ExecutionProfile) -> u32 {
    match profile {
        crate::cli::ExecutionProfile::GatewayBrokeredV1 => BROKERED_CONTROL_PROTOCOL_VERSION,
        crate::cli::ExecutionProfile::GatewayBrokeredCheckpointV1 => {
            BROKERED_CHECKPOINT_CONTROL_PROTOCOL_VERSION
        }
        crate::cli::ExecutionProfile::GatewayBrokeredWorkspaceWriteV1 => {
            BROKERED_WORKSPACE_WRITE_CONTROL_PROTOCOL_VERSION
        }
        crate::cli::ExecutionProfile::Legacy => CONTROL_PROTOCOL_VERSION,
        crate::cli::ExecutionProfile::PublicHeadlessV1 => CONTROL_PROTOCOL_VERSION,
    }
}

fn brokered_capability_profile(
    profile: crate::cli::ExecutionProfile,
) -> BrokeredCapabilityProfileIdentity {
    match profile {
        crate::cli::ExecutionProfile::GatewayBrokeredV1 => {
            BrokeredCapabilityProfileIdentity::task_only_v1()
        }
        crate::cli::ExecutionProfile::GatewayBrokeredCheckpointV1 => {
            BrokeredCapabilityProfileIdentity::workspace_checkpoint_v1()
        }
        crate::cli::ExecutionProfile::GatewayBrokeredWorkspaceWriteV1 => {
            BrokeredCapabilityProfileIdentity::workspace_write_v1()
        }
        crate::cli::ExecutionProfile::Legacy => {
            unreachable!("legacy execution has no brokered capability profile")
        }
        crate::cli::ExecutionProfile::PublicHeadlessV1 => {
            unreachable!("public headless has no brokered capability profile")
        }
    }
}

/// Processes a single JSONL input line.
// The line dispatcher threads every session subsystem; the parent watch joins
// the existing parameter set rather than reshaping the call sites.
#[allow(clippy::too_many_arguments)]
async fn process_input_line<W, R>(
    line: &str,
    engine: &mut CoshCore,
    lines: &mut tokio::io::Lines<R>,
    writer: &mut W,
    args: &CliArgs,
    session: &mut SessionRuntime,
    extensions: &mut HeadlessExtensionRuntime<'_>,
    protocol: &mut ProtocolState,
    parent_watch: &crate::parent_watch::ParentWatch,
) -> InputLineResult
where
    W: io::Write,
    R: AsyncBufReadExt + Unpin,
{
    if parent_watch.is_dead() {
        return InputLineResult::ParentLost;
    }
    let msg: InputMessage = match serde_json::from_str(line) {
        Ok(m) => m,
        Err(e) => {
            const ERROR: &str = "failed to parse stdin line as JSON";
            tracing::debug!("{ERROR}: {e}");
            engine.emit(
                writer,
                &OutputMessage::result_error_with_code(
                    &engine.session_id,
                    ERROR,
                    Some("InvalidJsonlInput"),
                ),
            );
            return InputLineResult::InvalidJson;
        }
    };

    if let Some(manager) = extensions.manager.as_deref_mut() {
        match extensions
            .live
            .refresh_linked_runtime(&engine.config, manager)
            .await
        {
            Ok(true) => {
                engine.drain_retired_extension_snapshots().await;
                if let Err(error) = extensions.live.persist_current_generation() {
                    tracing::error!("failed to persist linked extension generation: {error}");
                }
            }
            Ok(false) => {}
            Err(error) => tracing::warn!("linked extension reload deferred: {error}"),
        }
    }

    match msg {
        InputMessage::ControlRequest {
            request_id,
            request,
        } => match request {
            ShellControlRequest::Initialize {
                fire_session_start,
                protocol_version,
                capabilities,
                execution_profile,
                capability_profile,
            } => {
                engine.client_capabilities = capabilities;
                let runtime_tools = engine.tool_names();
                let negotiation = negotiate_profile(
                    protocol.profile,
                    protocol_version,
                    execution_profile.as_deref(),
                    capability_profile.as_ref(),
                    &runtime_tools,
                );
                let expected_capability_profile = protocol
                    .profile
                    .is_brokered()
                    .then(|| brokered_capability_profile(protocol.profile));
                if let Err(error) = negotiation {
                    let expected_version = if protocol.profile.is_brokered() {
                        brokered_protocol_version(protocol.profile)
                    } else {
                        CONTROL_PROTOCOL_VERSION
                    };
                    engine.emit(
                        writer,
                        &OutputMessage::initialize_negotiation_error(
                            &request_id,
                            expected_version,
                            protocol
                                .profile
                                .is_brokered()
                                .then(|| protocol.profile.wire_name()),
                            expected_capability_profile,
                            error,
                        ),
                    );
                    return InputLineResult::ProtocolMismatch;
                }
                protocol.initialized = true;
                engine.emit(
                    writer,
                    &OutputMessage::initialize_success_for_profile(
                        &request_id,
                        if protocol.profile.is_brokered() {
                            brokered_protocol_version(protocol.profile)
                        } else {
                            CONTROL_PROTOCOL_VERSION
                        },
                        protocol
                            .profile
                            .is_brokered()
                            .then(|| protocol.profile.wire_name()),
                        expected_capability_profile,
                        protocol
                            .profile
                            .is_brokered()
                            .then(|| runtime_tools.clone()),
                        !protocol.profile.is_brokered() && args.enable_shell_evidence_tool,
                    ),
                );
                let init_msg = OutputMessage::system_init(
                    &engine.session_id,
                    &engine.model,
                    runtime_tools,
                    session.resumable(),
                );
                engine.emit(writer, &init_msg);

                // Only the shell-owned transport may suppress SessionStart.
                // Generic headless clients keep the historical lifecycle even
                // if they send the optional control field themselves.
                if !protocol.profile.is_brokered()
                    && (fire_session_start || !args.cosh_shell_transport)
                {
                    fire_session_start_hooks(engine, writer).await;
                }

                // A resumed session may already exceed the soft threshold;
                // surface the same background-compaction recommendation here.
                session.recommend_auto_compaction(engine, writer);
            }
            ShellControlRequest::Interrupt => {
                engine.provider.cancel();
            }
            ShellControlRequest::Shutdown => return InputLineResult::Shutdown,
            ShellControlRequest::SwitchModel { model } => {
                if protocol.profile.is_brokered() {
                    engine.emit(
                        writer,
                        &OutputMessage::result_error_with_code(
                            &engine.session_id,
                            "switch_model is disabled by the gateway brokered profile",
                            Some("BrokeredProfileViolation"),
                        ),
                    );
                    return InputLineResult::Continue;
                }
                if model != crate::auth::trial_policy::MODEL
                    && crate::auth::trial_policy::decide(
                        &engine.config,
                        &crate::auth::trial_policy::ProviderIntent::from_env(),
                        true,
                        true,
                        true,
                    ) == crate::auth::trial_policy::TrialDecision::EcsIdentity
                    && (engine.trial_identity_provider.is_some()
                        || engine
                            .config
                            .ai
                            .providers
                            .values()
                            .any(crate::config::ProviderConfig::is_ecs_identity))
                {
                    engine.emit(
                        writer,
                        &OutputMessage::result_error_with_code(
                            &engine.session_id,
                            "ECS automatic access uses the fixed model auto; use /auth to configure another provider",
                            Some("EcsTrialModelFixed"),
                        ),
                    );
                    return InputLineResult::Continue;
                }
                engine.config.ai.active_model = Some(model.clone());
                engine.model = model.clone();
                engine.emit(
                    writer,
                    &OutputMessage::system_status(&format!("model_switched:{model}")),
                );
            }
            ShellControlRequest::ReloadConfig => {
                if protocol.profile.is_brokered() {
                    engine.emit(
                        writer,
                        &OutputMessage::result_error_with_code(
                            &engine.session_id,
                            "reload_config is disabled by the gateway brokered profile",
                            Some("BrokeredProfileViolation"),
                        ),
                    );
                    return InputLineResult::Continue;
                }
                engine.config =
                    load_runtime_config(args, std::path::Path::new(session.workspace_scope()));
                engine.emit(writer, &OutputMessage::system_status("config_reloaded"));
            }
            ShellControlRequest::ConfigOverride {
                approval_mode,
                allowed_tools: _,
            } => {
                if protocol.profile.is_brokered() {
                    engine.emit(
                        writer,
                        &OutputMessage::result_error_with_code(
                            &engine.session_id,
                            "config_override is disabled by the gateway brokered profile",
                            Some("BrokeredProfileViolation"),
                        ),
                    );
                    return InputLineResult::Continue;
                }
                if let Some(mode) = approval_mode {
                    engine.config.agent.approval_mode = mode;
                }
                engine.emit(
                    writer,
                    &OutputMessage::system_status("config_override_applied"),
                );
            }
        },

        InputMessage::User {
            message,
            session_id,
            shell_context,
            ecs_trial_context,
            ..
        } => {
            if auth::defer_auth(args) && !protocol.initialized {
                engine.emit(
                    writer,
                    &OutputMessage::result_error_with_code(
                        &engine.session_id,
                        "initialize is required before user input",
                        Some("InitializeRequired"),
                    ),
                );
                return InputLineResult::Continue;
            }
            if protocol.profile.is_brokered() && !protocol.initialized {
                engine.emit(
                    writer,
                    &OutputMessage::result_error_with_code(
                        &engine.session_id,
                        "gateway brokered profile requires a successful v2 initialize before user input",
                        Some("BrokeredProfileNotInitialized"),
                    ),
                );
                return InputLineResult::ProtocolMismatch;
            }
            if let Some(sid) = session_id {
                if !sid.is_empty() && sid != "default" && sid != engine.session_id {
                    let error = format!(
                        "session identity conflict: initialized {}, received {sid}",
                        engine.session_id
                    );
                    engine.emit(
                        writer,
                        &OutputMessage::result_error(&engine.session_id, &error),
                    );
                    return InputLineResult::Continue;
                }
            }
            if let Some(ctx) = shell_context {
                engine.shell_context = Some(ctx);
            }

            let trial_capable =
                auth::defer_auth(args) && engine.client_capabilities.can_handle_ecs_trial_v1;
            let previous_model = engine.model.clone();
            let mut selection = match trial::prepare(
                engine,
                trial_capable,
                ecs_trial_context.clone(),
            )
            .await
            {
                Ok(selection) => selection,
                Err(code) => {
                    let preference_error = code.starts_with("trial_preferences_");
                    if preference_error && !protocol.trial_preference_notice_shown {
                        engine.emit(
                            writer,
                            &OutputMessage::system_status(&format!(
                                "trial_preferences_unavailable:{code}"
                            )),
                        );
                        protocol.trial_preference_notice_shown = true;
                    }
                    let message = if preference_error {
                        "automatic access preferences are unavailable; automatic model access is disabled; use /auth"
                    } else if code == "EcsTrialDisabled" {
                        "automatic model access is disabled; use /auth to enable automatic access or configure a model"
                    } else {
                        "no model configured; use /auth to configure or re-enable a model"
                    };
                    engine.emit(
                        writer,
                        &OutputMessage::result_error_with_code(
                            &engine.session_id,
                            message,
                            Some(code),
                        ),
                    );
                    return InputLineResult::Continue;
                }
            };

            if selection == trial::Prepared::OAuthLogin {
                if !engine.client_capabilities.can_handle_oauth_first_use_v1 {
                    engine.emit(writer, &OutputMessage::result_error_with_code(&engine.session_id, "first-use access selection requires a matching Cosh Shell; use /auth to configure a provider", Some("ModelNotConfigured")));
                    return InputLineResult::Continue;
                }
                let mut buffered = Vec::new();
                let authenticated =
                    auth::request_oauth(&mut engine.config, lines, writer, &mut buffered).await;
                protocol.pending_input.extend(buffered);
                let Some(authenticated) = authenticated else {
                    engine.emit(
                        writer,
                        &OutputMessage::result_error_with_code(
                            &engine.session_id,
                            "authentication cancelled or unavailable; question was not sent",
                            Some("AuthenticationCancelled"),
                        ),
                    );
                    return InputLineResult::Continue;
                };
                engine.provider = crate::create_provider(&engine.config);
                let resolved = engine.config.resolve_provider();
                engine.model = resolved.model;
                engine.extra_params = resolved.extra_params;
                let expected = match &authenticated {
                    auth::FirstUseAuth::Configured => (None, None),
                    auth::FirstUseAuth::OAuth { generation, domain } => {
                        (Some(*generation), Some(domain.as_str()))
                    }
                };
                if !crate::auth::oauth::resume_binding_allowed(
                    engine.session_auth_generation(),
                    engine.session_auth_domain(),
                    expected.0,
                    expected.1,
                ) && (session.resumed
                    || session.record.compaction.is_some()
                    || engine
                        .messages
                        .iter()
                        .any(|message| message.role != "system"))
                {
                    engine.emit(
                        writer,
                        &OutputMessage::result_error_with_code(
                            &engine.session_id,
                            "login changed; start a new session",
                            Some("Cosh.OAuth.GenerationChanged"),
                        ),
                    );
                    return InputLineResult::Continue;
                }
                selection = match trial::prepare(engine, trial_capable, ecs_trial_context).await {
                    Ok(selection) if selection != trial::Prepared::OAuthLogin => selection,
                    _ => {
                        engine.emit(
                            writer,
                            &OutputMessage::result_error_with_code(
                                &engine.session_id,
                                "login is no longer available; question was not sent",
                                Some("OAuthLoginRequired"),
                            ),
                        );
                        return InputLineResult::Continue;
                    }
                };
                if let auth::FirstUseAuth::OAuth { generation, domain } = authenticated {
                    if crate::auth::oauth::history_admission(
                        Some(generation),
                        Some(&domain),
                        engine.provider.as_ref(),
                        &engine.config,
                    )
                    .is_err()
                    {
                        engine.emit(
                            writer,
                            &OutputMessage::result_error_with_code(
                                &engine.session_id,
                                "login changed; question was not sent",
                                Some("Cosh.OAuth.GenerationChanged"),
                            ),
                        );
                        return InputLineResult::Continue;
                    }
                    engine.restore_session_auth_generation(Some(generation));
                    engine.restore_session_auth_domain(Some(domain));
                } else if selection != trial::Prepared::Existing
                    || !matches!(
                        crate::auth::oauth::effective(&engine.config),
                        crate::auth::oauth::SourceState::NotSelected
                    )
                    || engine.provider.auth_generation().is_some()
                    || engine.provider.auth_domain().is_some()
                {
                    engine.emit(
                        writer,
                        &OutputMessage::result_error_with_code(
                            &engine.session_id,
                            "model access changed; question was not sent",
                            Some("Cosh.OAuth.GenerationChanged"),
                        ),
                    );
                    return InputLineResult::Continue;
                }
            }

            if selection == trial::Prepared::Trial && engine.model != previous_model {
                engine.emit(
                    writer,
                    &OutputMessage::system_status(&format!("model_switched:{}", engine.model)),
                );
            }

            if selection == trial::Prepared::Existing
                && auth::defer_auth(args)
                && crate::needs_auth(&engine.config)
            {
                let mut buffered = Vec::new();
                let provider = request_auth(&mut engine.config, lines, writer, &mut buffered).await;
                protocol.pending_input.extend(buffered);
                let Some(provider) = provider else {
                    engine.emit(
                        writer,
                        &OutputMessage::result_error_with_code(
                            &engine.session_id,
                            "authentication cancelled; configure a model with /auth",
                            Some("AuthenticationCancelled"),
                        ),
                    );
                    return InputLineResult::Continue;
                };
                engine.provider = provider;
                let resolved = engine.config.resolve_provider();
                engine.model = resolved.model;
                engine.extra_params = resolved.extra_params;
            }

            session.refresh_background_compaction(engine);

            // Reset per-turn metrics before each user message
            engine.metrics = TurnMetrics::default();
            let start = std::time::Instant::now();

            let raw_user_input = args
                .cosh_shell_transport
                .then_some(message.raw_user_input.as_deref())
                .flatten();
            // Dropping the turn future cancels the in-flight provider request:
            // an orphaned core must not keep streaming (and billing) after the
            // shell is gone (issue #10315).
            let turn_result = tokio::select! {
                result = engine.handle_user_message_with_raw_input(&message.content, raw_user_input, lines, writer) => result,
                _ = parent_watch.notified() => {
                    engine.audit.finalize_parent_lost();
                    return InputLineResult::ParentLost;
                }
            };
            if let Some(access) = engine.trial_access.as_ref() {
                protocol.pending_input.extend(access.drain_input());
            }
            let ecs_auto_prefix_tokens = (matches!(&turn_result, Ok(AgentTurnOutcome::Completed))
                && engine.trial_identity_provider.is_some()
                && engine
                    .trial_access
                    .as_ref()
                    .is_some_and(|access| access.completed_request()))
            .then(|| engine.estimate_prefix_tokens());
            session.record.ecs_auto_history_tokens =
                ecs_auto_prefix_tokens.map(|prefix| engine.effective_history_tokens(prefix));
            session.record.ecs_auto_prefix_tokens = ecs_auto_prefix_tokens;
            let persist_result = session.persist(engine);
            let mut end = InputLineResult::Continue;
            match combine_turn_and_persist(turn_result, persist_result) {
                Ok(()) => {
                    let duration = start.elapsed();
                    let result_msg = successful_turn_result(&engine.session_id, duration);
                    session.recommend_auto_compaction(engine, writer);
                    // Emit the result before awaiting telemetry so a stalled
                    // metadata probe does not delay the visible turn result.
                    engine.emit(writer, &result_msg);
                    let _ = sls::emit(&engine.build_sls_record(duration)).await;
                }
                Err(failure) => {
                    let trial_failure = engine
                        .trial_access
                        .as_ref()
                        .and_then(|access| access.failure());
                    let result = failure.interactive_result(
                        &engine.session_id,
                        trial_failure.as_ref(),
                        engine.client_capabilities.can_handle_turn_cancelled,
                        args.cosh_shell_transport,
                        start.elapsed(),
                    );
                    if let Some(result) = result {
                        // Emit the result before awaiting telemetry so a stalled
                        // metadata probe does not delay the visible turn result.
                        engine.emit(writer, &result);
                        let _ = sls::emit(&engine.build_sls_record(start.elapsed())).await;
                    } else {
                        end = InputLineResult::Shutdown;
                    }
                }
            }
            engine.drain_retired_extension_snapshots().await;
            if extensions.manager.is_some() {
                if let Err(error) = extensions.live.persist_current_generation() {
                    tracing::error!("failed to persist activated extension generation: {error}");
                }
            }
            return end;
        }

        InputMessage::ControlResponse { .. } => {}
        // Receipts only matter to an interactive `wait_for_approval` loop;
        // the headless path never waits on one.
        InputMessage::ApprovalReceipt { .. } | InputMessage::EcsTrialControl { .. } => {}
        InputMessage::RegistryRequest {
            request_id,
            domain,
            action,
            params,
        } => {
            let Some(manager) = extensions.manager.as_deref_mut() else {
                engine.emit(
                    writer,
                    &OutputMessage::RegistryResponse {
                        request_id,
                        success: false,
                        data: None,
                        error: Some(
                            "registry mutation is disabled by the gateway brokered profile"
                                .to_string(),
                        ),
                    },
                );
                return InputLineResult::Continue;
            };
            let mut response = crate::registry::handle_registry_request(
                &request_id,
                &domain,
                &action,
                &params,
                &mut engine.config,
                manager,
                None,
                Some(extensions.live),
            )
            .await;
            if domain == "auth"
                && matches!(
                    action.as_str(),
                    "activate" | "activate_trial" | "configure" | "delete"
                )
                && matches!(
                    &response,
                    OutputMessage::RegistryResponse { success: true, .. }
                )
            {
                let resolved = engine.config.resolve_provider();
                engine.provider = crate::create_provider(&engine.config);
                engine.model = resolved.model;
                engine.extra_params = resolved.extra_params;
                if session.record.was_loaded {
                    session.refresh_background_compaction(engine);
                    if let Err(error) = session.persist(engine) {
                        tracing::warn!(error = ?error, "provider selection session save failed");
                        response = OutputMessage::RegistryResponse {
                            request_id,
                            success: false,
                            data: Some(serde_json::json!({
                                "provider_updated": true,
                                "error_code": error.code(),
                            })),
                            error: Some(format!(
                                "Provider updated, but the session model could not be saved: {error}. The current session uses the selected provider; a later question will retry session saving."
                            )),
                        };
                    }
                }
            }
            engine.emit(writer, &response);
            engine.drain_retired_extension_snapshots().await;
        }
    }
    InputLineResult::Continue
}

struct HeadlessExtensionRuntime<'a> {
    manager: Option<&'a mut ExtensionManager>,
    live: &'a crate::registry::LiveExtensionRuntime,
}

struct SessionRuntime {
    store: Option<SessionStore>,
    /// Held for the whole life of this process so a task-budget sweep from any
    /// other process treats the session as being interacted with right now.
    /// Dropped implicitly on exit, and released by the kernel if the process dies.
    live_lease: Option<SessionLock>,
    workspace_scope: String,
    record: PersistedSession,
    auto_persist: bool,
    resumed: bool,
    notice: PersistenceNotice,
}

/// Limits how often one refusal reason is logged, not how often it is retried.
///
/// Each user turn makes exactly one persistence attempt. Nothing about a refused
/// commit is permanent for the rest of the process: another process can reclaim
/// sessions, and the retention leg re-runs on every later turn, so the next turn
/// has to try again. What must not repeat is the log line.
#[derive(Default)]
struct PersistenceNotice {
    budget_refusal_logged: bool,
}

impl PersistenceNotice {
    fn record(&mut self, error: &SessionError) {
        if matches!(error, SessionError::BudgetExhausted { .. }) && !self.budget_refusal_logged {
            self.budget_refusal_logged = true;
            // The turn error tells the user; this is the durable evidence that
            // commits started being refused. Suppressing the *attempt* here as
            // well would report every later turn as persisted while its
            // transcript was silently dropped, and would never notice the budget
            // being freed.
            tracing::warn!("session persistence refused by the task budget: {error:?}");
        }
    }
}

impl Drop for SessionRuntime {
    fn drop(&mut self) {
        if !self.record.was_loaded {
            if let (Some(store), Some(lease)) = (self.store.as_ref(), self.live_lease.as_ref()) {
                if let Err(cleanup_error) =
                    store.cleanup_rejected_commit(&self.record.session_id, lease)
                {
                    tracing::warn!("uncommitted session exit cleanup failed: {cleanup_error}");
                }
            }
        }
    }
}

impl SessionRuntime {
    fn restore_context(&self, engine: &mut CoshCore) {
        engine.messages = self.record.messages.clone();
        engine.restore_session_auth_generation(self.record.auth_generation);
        engine.restore_session_auth_domain(self.record.auth_domain.clone());
        engine.compaction.load_state(
            self.record.compaction.clone(),
            self.record.compaction_revision,
        );
    }
    fn initialize(args: &CliArgs, config: &CoreConfig) -> Result<Self, SessionError> {
        let workspace = args.workspace_root();
        let binding = if args.resume.is_some() {
            crate::auth::oauth::current_binding(config).map_err(|_| {
                SessionError::InvalidRequest {
                    message: "OAuth history binding unavailable".into(),
                }
            })?
        } else {
            None
        };
        #[cfg(not(test))]
        let store_result = SessionStore::for_workspace(&config.session.persist_dir, &workspace);
        #[cfg(test)]
        let store_result =
            SessionStore::for_test_workspace(&config.session.persist_dir, &workspace);
        let store = match store_result {
            Ok(store) => Some(store),
            // Resume cannot proceed without the store, but a fresh turn can:
            // degrade to a non-resumable session instead of refusing to run.
            Err(error) => {
                if args.resume.is_some() {
                    return Err(error);
                }
                tracing::warn!("session persistence disabled: {error}");
                None
            }
        };
        let workspace_scope = store
            .as_ref()
            .map(|store| store.workspace_scope().to_string())
            .unwrap_or_else(|| workspace.to_string_lossy().into_owned());
        let mut live_lease = None;
        let mut resumed_flag = args.resume.is_some();
        let record = match (args.resume.as_deref(), store.as_ref()) {
            (Some(value), Some(store)) => {
                let session_id = ProviderSessionId::parse(value)?;
                live_lease = store.acquire_resume_live_lease(&session_id)?;
                let mut resumed = match store.load(&session_id) {
                    Ok(resumed) => resumed,
                    Err(error) => {
                        if let Some(lease) = live_lease.as_ref() {
                            if let Err(cleanup_error) =
                                store.cleanup_failed_resume(&session_id, lease)
                            {
                                tracing::warn!(
                                    "failed resume activity cleanup failed: {cleanup_error}"
                                );
                            }
                        }
                        return Err(error);
                    }
                };
                if !crate::auth::oauth::resume_binding_allowed(
                    resumed.auth_generation,
                    resumed.auth_domain.as_deref(),
                    binding.as_ref().map(|(generation, _)| *generation),
                    binding.as_ref().map(|(_, domain)| domain.as_str()),
                ) {
                    tracing::info!(
                        code = "Cosh.OAuth.GenerationChanged",
                        "resumed history belongs to a different login generation; starting a new session"
                    );
                    if let Some(lease) = live_lease.take() {
                        if let Err(cleanup_error) = store.cleanup_failed_resume(&session_id, &lease)
                        {
                            tracing::warn!(
                                "generation-mismatched resume cleanup failed: {cleanup_error}"
                            );
                        }
                    }
                    resumed_flag = false;
                    PersistedSession::new(
                        ProviderSessionId::new(),
                        workspace_scope.clone(),
                        String::new(),
                        Vec::new(),
                    )
                } else {
                    // A resumed session is being interacted with right now, but its
                    // envelope still carries the clock of the last turn before the
                    // idle gap. Without a re-commit here, the task budget's
                    // least-recently-interacted ordering sees the oldest session of
                    // this user, so a sweep from any other process can reclaim it
                    // mid-turn; this turn's own commit then fails with Conflict and
                    // the work is lost.
                    //
                    // Best effort on purpose: refusing the resume when the stamp
                    // cannot be written would block the current interaction, which
                    // the budget contract forbids. The turn's own commit retries it.
                    if config.session.auto_persist {
                        if let Err(error) = store.persist(&mut resumed) {
                            tracing::warn!("resumed session clock not refreshed: {error}");
                        }
                    }
                    resumed
                }
            }
            _ => PersistedSession::new(
                ProviderSessionId::new(),
                workspace_scope.clone(),
                String::new(),
                Vec::new(),
            ),
        };
        Ok(Self {
            store,
            live_lease,
            workspace_scope,
            record,
            auto_persist: config.session.auto_persist,
            resumed: resumed_flag,
            notice: PersistenceNotice::default(),
        })
    }

    fn workspace_scope(&self) -> &str {
        &self.workspace_scope
    }

    fn finalize_model(&mut self, resolved_model: &str, explicit_override: bool) {
        if !self.resumed || explicit_override || self.record.model.is_empty() {
            self.record.model = resolved_model.to_string();
        }
    }

    fn refresh_background_compaction(&mut self, engine: &mut CoshCore) {
        if !self.auto_persist
            || !self.record.was_loaded
            || self.record.session_id.as_str() != engine.session_id
        {
            return;
        }
        let Some(store) = self.store.as_ref() else {
            return;
        };
        let saved = match store.load(&self.record.session_id) {
            Ok(saved) => saved,
            Err(error) => {
                tracing::warn!(error = ?error, "background compaction refresh failed");
                return;
            }
        };
        if saved.generation <= self.record.generation
            || saved.compaction_revision <= engine.compaction.revision()
        {
            return;
        }
        if !crate::auth::oauth::resume_binding_allowed(
            saved.auth_generation,
            saved.auth_domain.as_deref(),
            engine.session_auth_generation(),
            engine.session_auth_domain(),
        ) {
            return;
        }
        // Compare the durable redaction without changing live provider context.
        let mut persisted_messages = engine.messages.clone();
        crate::redaction::redact_messages(&mut persisted_messages);
        if crate::compaction::source_digest(&persisted_messages)
            != crate::compaction::source_digest(&saved.messages)
        {
            tracing::warn!("background compaction transcript differs from live session");
            return;
        }
        engine
            .compaction
            .load_state(saved.compaction.clone(), saved.compaction_revision);
        self.record = saved;
    }

    fn persist(&mut self, engine: &CoshCore) -> Result<(), SessionError> {
        if !self.auto_persist || self.store.is_none() {
            return Ok(());
        }
        self.record.messages = engine.messages.clone();
        self.record.model = engine.model.clone();
        if self.record.ecs_auto_history_tokens.is_some()
            && (engine.model != crate::auth::trial_policy::MODEL
                || !trial::ecs_auto_selected(&engine.config))
        {
            self.record.ecs_auto_history_tokens = None;
            self.record.ecs_auto_prefix_tokens = None;
        }
        self.record.auth_generation = engine.session_auth_generation();
        self.record.auth_domain = engine.session_auth_domain().map(str::to_owned);
        // Emergency in-run compaction updates the projection in memory; it
        // commits together with the transcript it belongs to.
        self.record.compaction = engine.compaction.state().cloned();
        // The revision clock is persisted even when no projection survives, so
        // the next commit cannot reuse an already published revision.
        self.record.compaction_revision = engine.compaction.revision();
        self.commit()
    }

    /// Commits the current record once. Split out of [`Self::persist`] so the
    /// retry contract is testable without building a provider-backed engine.
    fn commit(&mut self) -> Result<(), SessionError> {
        if !self.auto_persist {
            return Ok(());
        }
        let Some(store) = self.store.as_ref() else {
            return Ok(());
        };
        let result = (|| {
            if self.live_lease.is_none() {
                self.live_lease = store.acquire_live_lease(&self.record.session_id)?;
            }
            store.persist(&mut self.record)
        })();
        if let Err(error) = &result {
            self.notice.record(error);
            if let Some(lease) = self.live_lease.as_ref() {
                match store.cleanup_rejected_commit(&self.record.session_id, lease) {
                    Ok(true) => {
                        self.live_lease.take();
                    }
                    Ok(false) => {}
                    Err(cleanup_error) => tracing::warn!(
                        "uncommitted session activity cleanup failed: {cleanup_error}"
                    ),
                }
            }
        }
        result
    }

    fn resumable(&self) -> bool {
        self.auto_persist && self.store.is_some()
    }

    /// Runs idle-boundary automatic compaction when the soft threshold is
    /// crossed, with per-context-revision failure suppression.
    /// Emits a background-compaction recommendation when the soft threshold
    /// is crossed at an idle boundary.
    ///
    /// The recommendation is a cheap synchronous status line; the shell owns
    /// the actual compactor process (`cosh-core --compact`) so this process
    /// can exit and the user gets the normal shell prompt back immediately.
    /// The payload carries the context revision (generation + projection
    /// revision) so the shell can suppress retrigger loops per revision.
    fn recommend_auto_compaction<W: io::Write>(&self, engine: &mut CoshCore, writer: &mut W) {
        let policy = &engine.config.session.compaction;
        if !policy.enabled || !policy.auto || !self.resumable() {
            return;
        }
        let ecs_history = self.record.ecs_auto_history_tokens;
        let ecs_provider;
        let provider: &dyn crate::provider::ContentGenerator = if ecs_history.is_some() {
            if engine.model != crate::auth::trial_policy::MODEL {
                return;
            }
            let Some(provider) = trial::ecs_auto_compactor(&engine.config) else {
                return;
            };
            ecs_provider = provider;
            &ecs_provider
        } else {
            if engine.trial_access.is_some() || trial::ecs_auto_selected(&engine.config) {
                return;
            }
            engine.provider.as_ref()
        };
        let capability = ModelCapability::resolve(
            policy,
            engine.config.agent.session_token_limit,
            &engine.model,
            Some(provider),
        );
        let (prefix_tokens, history_tokens) = if let Some(history) = ecs_history {
            (
                crate::compaction::ecs_auto_prefix_tokens(&engine.config, &self.record),
                history,
            )
        } else {
            let prefix = engine.estimate_prefix_tokens();
            (prefix, engine.effective_history_tokens(prefix))
        };
        let budget = ContextBudget::compute(capability, prefix_tokens, policy);
        if !budget.over_trigger(history_tokens) {
            return;
        }
        let compacted_through = engine
            .compaction
            .state()
            .map(|state| state.compacted_through)
            .unwrap_or(0);
        match crate::compaction::has_new_compactable_prefix(
            &engine.messages,
            policy.preserve_recent_runs,
            compacted_through,
            ecs_history.is_some(),
        ) {
            Ok(true) => {}
            Ok(false) => return,
            Err(error) => {
                tracing::warn!(
                    session_id = %self.record.session_id,
                    "automatic compaction preflight rejected the transcript: {error}"
                );
                return;
            }
        }
        // Bind to the durable revision clock, not the live projection: this
        // recommendation is emitted right after a persist, and a projection
        // that sanitization later rejects must not make it look stale.
        let projection_revision = engine.compaction.revision();
        // Versioned protocol: the shell must be able to bind the recommendation
        // to the exact session and context revision it was emitted for, and
        // reject anything malformed. Field order is fixed:
        //   compaction_recommended_v1:<session-id>:<generation>:<revision>:<history>:<usable>
        engine.emit(
            writer,
            &OutputMessage::system_status(&format!(
                "compaction_recommended_v1:{}:{}:{}:{}:{}",
                self.record.session_id,
                self.record.generation,
                projection_revision,
                history_tokens,
                budget.usable_history
            )),
        );
    }
}

struct TurnFailure {
    message: String,
    error_code: Option<&'static str>,
    max_turns: Option<u32>,
    session_error_code: Option<&'static str>,
}

const TURN_CANCELLED: &str = "turn_cancelled";

fn successful_turn_result(session_id: &str, duration: std::time::Duration) -> OutputMessage {
    OutputMessage::Result {
        subtype: Some("success".to_string()),
        is_error: false,
        result: None,
        errors: None,
        error_code: None,
        max_turns: None,
        session_error_code: None,
        session_error_phase: None,
        session_id: Some(session_id.to_string()),
        env_delta: None,
        duration_ms: Some(duration.as_millis() as u64),
    }
}

impl TurnFailure {
    fn output_message(&self, session_id: &str) -> OutputMessage {
        match self.session_error_code {
            Some(code) => {
                OutputMessage::session_result_error(session_id, &self.message, code, "persist")
            }
            None if self.error_code == Some("max_turns") && self.max_turns.is_some() => {
                OutputMessage::max_turns_result_error(
                    session_id,
                    &self.message,
                    self.max_turns.unwrap_or_default(),
                )
            }
            None => {
                OutputMessage::result_error_with_code(session_id, &self.message, self.error_code)
            }
        }
    }

    fn interactive_result(
        &self,
        session_id: &str,
        trial_failure: Option<&crate::provider::ProviderFailure>,
        supports_turn_cancelled: bool,
        shell_transport: bool,
        duration: std::time::Duration,
    ) -> Option<OutputMessage> {
        let cancelled = self.error_code == Some(TURN_CANCELLED);
        let trial_code = trial_failure
            .filter(|failure| {
                self.session_error_code.is_none()
                    && (!cancelled || failure.code != "trial_cancelled")
            })
            .map(|failure| failure.code.as_str());

        if cancelled {
            if let Some(code) = trial_code {
                return Some(OutputMessage::result_error_with_code(
                    session_id,
                    &format!("provider access failed [{code}]"),
                    Some(code),
                ));
            }
            if !supports_turn_cancelled {
                // Older Shell already handles EOF after its own interrupt.
                // A result would either be reported as a failure or rejected
                // while the question is still pending.
                return (!shell_transport).then(|| successful_turn_result(session_id, duration));
            }
        }
        let mut result = self.output_message(session_id);
        if let (Some(code), OutputMessage::Result { error_code, .. }) = (trial_code, &mut result) {
            *error_code = Some(code.to_string());
        }
        Some(result)
    }
}

fn combine_turn_and_persist(
    turn: Result<AgentTurnOutcome, String>,
    persist: Result<(), SessionError>,
) -> Result<(), TurnFailure> {
    match (turn, persist) {
        (Ok(AgentTurnOutcome::Completed), Ok(())) => Ok(()),
        (Ok(AgentTurnOutcome::Cancelled), Ok(())) => Err(TurnFailure {
            message: "user requested cancellation".to_string(),
            error_code: Some(TURN_CANCELLED),
            max_turns: None,
            session_error_code: None,
        }),
        (Ok(AgentTurnOutcome::MaxTurns { limit }), Ok(())) => Err(TurnFailure {
            message: crate::core::max_turns_error(limit),
            error_code: Some("max_turns"),
            max_turns: Some(limit),
            session_error_code: None,
        }),
        (Err(turn_error), Ok(())) => Err(TurnFailure {
            error_code: None,
            max_turns: None,
            message: turn_error,
            session_error_code: None,
        }),
        (Ok(AgentTurnOutcome::Completed | AgentTurnOutcome::Cancelled), Err(persist_error)) => {
            Err(TurnFailure {
                message: format!(
                    "session persistence failed [{}]: {persist_error}",
                    persist_error.code()
                ),
                error_code: None,
                max_turns: None,
                session_error_code: Some(persist_error.code()),
            })
        }
        (Ok(AgentTurnOutcome::MaxTurns { limit }), Err(persist_error)) => Err(TurnFailure {
            message: format!(
                "{}; session persistence failed [{}]: {persist_error}",
                crate::core::max_turns_error(limit),
                persist_error.code()
            ),
            error_code: None,
            max_turns: None,
            session_error_code: Some(persist_error.code()),
        }),
        (Err(turn_error), Err(persist_error)) => Err(TurnFailure {
            message: format!(
                "{turn_error}; session persistence failed [{}]: {persist_error}",
                persist_error.code()
            ),
            error_code: None,
            max_turns: None,
            session_error_code: Some(persist_error.code()),
        }),
    }
}

fn emit_session_error<W: io::Write>(
    writer: &mut W,
    requested_id: Option<&str>,
    error: &SessionError,
) {
    let session_id = requested_id.unwrap_or("<new>");
    let message = format!("session recovery failed [{}]: {error}", error.code());
    if let Ok(json) = serde_json::to_string(&OutputMessage::session_result_error(
        session_id,
        &message,
        error.code(),
        "load",
    )) {
        let _ = writeln!(writer, "{json}");
        let _ = writer.flush();
    }
}

fn apply_cli_overrides(args: &CliArgs, config: &mut CoreConfig) {
    if let Some(ref model) = args.model {
        config.ai.active_model = Some(model.clone());
    }
    if let Some(ref mode) = args.approval_mode {
        config.agent.approval_mode = *mode;
    }
    if let Some(ref tools) = args.allowed_tools {
        config.agent.allowed_tools = tools
            .split(',')
            .map(str::trim)
            .filter(|tool| !tool.is_empty())
            .map(ToString::to_string)
            .collect();
    }
}

fn load_runtime_config(args: &CliArgs, workspace: &std::path::Path) -> CoreConfig {
    let mut config = if args.bare {
        CoreConfig::load_bare()
    } else {
        CoreConfig::load_for_workspace(workspace)
    };
    apply_cli_overrides(args, &mut config);
    config
}

#[cfg(test)]
mod tests {
    use std::fs;

    use clap::Parser;

    use super::*;

    #[test]
    fn brokered_profile_requires_exact_v3_profile_and_inventory() {
        let profile = crate::cli::ExecutionProfile::GatewayBrokeredV1;
        let capability_profile = BrokeredCapabilityProfileIdentity::task_only_v1();
        let runtime_tools = vec!["ask_user_question".to_string()];
        assert!(negotiate_profile(
            profile,
            Some(BROKERED_CONTROL_PROTOCOL_VERSION),
            Some(profile.wire_name()),
            Some(&capability_profile),
            &runtime_tools,
        )
        .is_ok());
        assert!(negotiate_profile(
            profile,
            None,
            Some(profile.wire_name()),
            Some(&capability_profile),
            &runtime_tools,
        )
        .is_err());
        assert!(negotiate_profile(
            profile,
            Some(BROKERED_CONTROL_PROTOCOL_VERSION),
            Some(profile.wire_name()),
            None,
            &runtime_tools,
        )
        .is_err());
        assert!(negotiate_profile(
            profile,
            Some(BROKERED_CONTROL_PROTOCOL_VERSION),
            Some("legacy"),
            Some(&capability_profile),
            &runtime_tools,
        )
        .is_err());
    }

    #[test]
    fn brokered_profile_rejects_digest_and_inventory_drift() {
        let profile = crate::cli::ExecutionProfile::GatewayBrokeredV1;
        let mut drifted_identity = BrokeredCapabilityProfileIdentity::task_only_v1();
        drifted_identity.manifest_digest = "0".repeat(64);

        assert!(negotiate_profile(
            profile,
            Some(BROKERED_CONTROL_PROTOCOL_VERSION),
            Some(profile.wire_name()),
            Some(&drifted_identity),
            &["ask_user_question".to_string()],
        )
        .unwrap_err()
        .contains("manifest digest"));
        assert!(negotiate_profile(
            profile,
            Some(BROKERED_CONTROL_PROTOCOL_VERSION),
            Some(profile.wire_name()),
            Some(&BrokeredCapabilityProfileIdentity::task_only_v1()),
            &["ask_user_question".to_string(), "shell".to_string()],
        )
        .unwrap_err()
        .contains("tool inventory"));
    }

    #[test]
    fn checkpoint_profile_requires_exact_v4_profile_and_inventory() {
        let profile = crate::cli::ExecutionProfile::GatewayBrokeredCheckpointV1;
        let capability_profile = BrokeredCapabilityProfileIdentity::workspace_checkpoint_v1();
        let runtime_tools = vec![
            "ask_user_question".to_string(),
            "workspace_checkpoint_create".to_string(),
        ];

        assert!(negotiate_profile(
            profile,
            Some(BROKERED_CHECKPOINT_CONTROL_PROTOCOL_VERSION),
            Some(profile.wire_name()),
            Some(&capability_profile),
            &runtime_tools,
        )
        .is_ok());
        assert!(negotiate_profile(
            profile,
            Some(BROKERED_CONTROL_PROTOCOL_VERSION),
            Some(profile.wire_name()),
            Some(&capability_profile),
            &runtime_tools,
        )
        .is_err());
        assert!(negotiate_profile(
            profile,
            Some(BROKERED_CHECKPOINT_CONTROL_PROTOCOL_VERSION),
            Some(profile.wire_name()),
            Some(&BrokeredCapabilityProfileIdentity::task_only_v1()),
            &runtime_tools,
        )
        .is_err());
        assert!(negotiate_profile(
            profile,
            Some(BROKERED_CHECKPOINT_CONTROL_PROTOCOL_VERSION),
            Some(profile.wire_name()),
            Some(&capability_profile),
            &[
                "workspace_checkpoint_create".to_string(),
                "ask_user_question".to_string()
            ],
        )
        .is_err());
    }

    #[test]
    fn task_only_v3_rejects_checkpoint_v4_identity_and_inventory() {
        let profile = crate::cli::ExecutionProfile::GatewayBrokeredV1;

        assert!(negotiate_profile(
            profile,
            Some(BROKERED_CHECKPOINT_CONTROL_PROTOCOL_VERSION),
            Some(crate::cli::ExecutionProfile::GatewayBrokeredCheckpointV1.wire_name()),
            Some(&BrokeredCapabilityProfileIdentity::workspace_checkpoint_v1()),
            &[
                "ask_user_question".to_string(),
                "workspace_checkpoint_create".to_string(),
            ],
        )
        .is_err());
    }

    #[test]
    fn workspace_write_profile_requires_exact_v5_profile_and_inventory() {
        let profile = crate::cli::ExecutionProfile::GatewayBrokeredWorkspaceWriteV1;
        let capability_profile = BrokeredCapabilityProfileIdentity::workspace_write_v1();
        let runtime_tools = vec!["ask_user_question".to_string(), "write_file".to_string()];

        assert!(negotiate_profile(
            profile,
            Some(BROKERED_WORKSPACE_WRITE_CONTROL_PROTOCOL_VERSION),
            Some(profile.wire_name()),
            Some(&capability_profile),
            &runtime_tools,
        )
        .is_ok());
        assert!(negotiate_profile(
            profile,
            Some(BROKERED_CHECKPOINT_CONTROL_PROTOCOL_VERSION),
            Some(profile.wire_name()),
            Some(&capability_profile),
            &runtime_tools,
        )
        .is_err());
        assert!(negotiate_profile(
            profile,
            Some(BROKERED_WORKSPACE_WRITE_CONTROL_PROTOCOL_VERSION),
            Some(profile.wire_name()),
            Some(&BrokeredCapabilityProfileIdentity::task_only_v1()),
            &runtime_tools,
        )
        .is_err());
        assert!(negotiate_profile(
            profile,
            Some(BROKERED_WORKSPACE_WRITE_CONTROL_PROTOCOL_VERSION),
            Some(profile.wire_name()),
            Some(&capability_profile),
            &["write_file".to_string(), "ask_user_question".to_string()],
        )
        .is_err());
    }

    #[test]
    fn legacy_profile_keeps_unversioned_and_v1_compatibility() {
        let profile = crate::cli::ExecutionProfile::Legacy;
        assert!(negotiate_profile(profile, None, None, None, &[]).is_ok());
        assert!(
            negotiate_profile(profile, Some(CONTROL_PROTOCOL_VERSION), None, None, &[],).is_ok()
        );
        assert!(negotiate_profile(
            profile,
            Some(BROKERED_CONTROL_PROTOCOL_VERSION),
            Some("gateway_brokered_v1"),
            None,
            &[],
        )
        .is_err());
    }

    #[test]
    fn cancelled_turn_emits_an_interruption_result() {
        let failure = combine_turn_and_persist(Ok(AgentTurnOutcome::Cancelled), Ok(()))
            .expect_err("cancelled turn");
        assert!(matches!(
            failure.output_message("session"),
            OutputMessage::Result {
                is_error: true,
                error_code: Some(code),
                ..
            } if code == "turn_cancelled"
        ));
    }

    #[test]
    fn interactive_trial_stop_preserves_the_turn_outcome_and_real_failures() {
        use crate::provider::{DispatchState, ProviderFailure, ProviderFailureKind};
        use std::time::Duration;

        let mut trial_failure = ProviderFailure {
            code: "trial_cancelled".into(),
            kind: ProviderFailureKind::Other,
            dispatch: DispatchState::Accepted,
            request_id: None,
        };
        let cancellation = combine_turn_and_persist(Ok(AgentTurnOutcome::Cancelled), Ok(()))
            .expect_err("cancelled turn");
        let result = cancellation.interactive_result(
            "session",
            Some(&trial_failure),
            true,
            true,
            Duration::ZERO,
        );
        assert!(matches!(result, Some(OutputMessage::Result {
            error_code: Some(code), session_error_code: None, ..
        }) if code == TURN_CANCELLED));

        trial_failure.code = "trial_provider_error".into();
        let result = cancellation.interactive_result(
            "session",
            Some(&trial_failure),
            true,
            true,
            Duration::ZERO,
        );
        assert!(matches!(result, Some(OutputMessage::Result {
            is_error: true, error_code: Some(code), ..
        }) if code == "trial_provider_error"));

        let temp = tempfile::tempdir().unwrap();
        let store = store_at(&temp.path().join("sessions"), temp.path());
        let mut runtime = runtime_for_store(store);
        let mut concurrent = runtime.record.clone();
        runtime
            .store
            .as_ref()
            .unwrap()
            .persist(&mut concurrent)
            .unwrap();
        let failure = combine_turn_and_persist(Ok(AgentTurnOutcome::Cancelled), runtime.commit())
            .expect_err("persistence failure");
        for code in ["trial_cancelled", "trial_provider_error"] {
            trial_failure.code = code.into();
            let result = failure.interactive_result(
                "session",
                Some(&trial_failure),
                true,
                true,
                Duration::ZERO,
            );
            assert!(matches!(result, Some(OutputMessage::Result {
                is_error: true, error_code: None,
                session_error_code: Some(code), session_error_phase: Some(phase), ..
            }) if code == "conflict" && phase == "persist"));
        }
    }

    #[test]
    fn typed_max_turn_outcome_sets_structured_result_fields() {
        let failure = combine_turn_and_persist(Ok(AgentTurnOutcome::MaxTurns { limit: 5 }), Ok(()))
            .expect_err("max-turn outcome");

        assert_eq!(failure.error_code, Some("max_turns"));
        assert_eq!(failure.max_turns, Some(5));
        assert_eq!(failure.message, "Agent exceeded max turns (5)");
        assert_eq!(failure.session_error_code, None);
    }

    #[test]
    fn matching_provider_error_text_stays_an_ordinary_failure() {
        let failure = combine_turn_and_persist(Err(crate::core::max_turns_error(5)), Ok(()))
            .expect_err("provider error");

        assert_eq!(failure.error_code, None);
        assert_eq!(failure.max_turns, None);
        assert_eq!(failure.message, "Agent exceeded max turns (5)");
        assert_eq!(failure.session_error_code, None);
    }

    #[test]
    fn bare_reload_keeps_project_config_isolated() {
        let workspace = tempfile::tempdir().expect("temp workspace");
        let project_config = workspace.path().join(".copilot-shell/config.toml");
        fs::create_dir_all(project_config.parent().expect("config parent"))
            .expect("create project config directory");
        fs::write(
            project_config,
            "[agent]\napproval_mode = \"project-only-mode\"\n",
        )
        .expect("write project config");
        let args = CliArgs::try_parse_from(["cosh-core", "--headless", "--bare"])
            .expect("parse bare args");

        let config = load_runtime_config(&args, workspace.path());

        assert_eq!(config.agent.approval_mode, ApprovalMode::Recommend);
        assert!(!config.session.auto_persist);
    }

    /// Builds a runtime around an already-configured store, so the commit
    /// contract can be driven without a provider-backed engine.
    fn runtime_for_store(store: SessionStore) -> SessionRuntime {
        let workspace_scope = store.workspace_scope().to_string();
        let record = PersistedSession::new(
            ProviderSessionId::new(),
            workspace_scope.clone(),
            "mock-model".to_string(),
            Vec::new(),
        );
        SessionRuntime {
            store: Some(store),
            live_lease: None,
            workspace_scope,
            record,
            auto_persist: true,
            resumed: false,
            notice: PersistenceNotice::default(),
        }
    }

    #[test]
    fn a_registry_error_cleans_first_commit_controls_and_allows_retry() {
        let temp = tempfile::tempdir().unwrap();
        let workspace = temp.path().to_path_buf();
        let root = temp.path().join("sessions");
        let store = store_at(&root, &workspace);
        let mut runtime = runtime_for_store(store);
        let store = runtime.store.as_ref().unwrap();
        runtime.live_lease = store
            .acquire_live_lease(&runtime.record.session_id)
            .unwrap();
        let index = root.join(".budget/00000000-0000-4000-8000-000000000000.json");
        let original = fs::read(&index).unwrap();
        fs::write(&index, b"invalid location index").unwrap();
        runtime.record.messages = vec![crate::provider::Message::user("before registry failure")];
        let result = runtime.commit();
        assert!(matches!(result, Err(SessionError::Io { .. })));
        let envelope = runtime
            .store
            .as_ref()
            .unwrap()
            .session_file(&runtime.record.session_id);
        let scope = envelope.parent().unwrap();
        assert!(
            !scope
                .join(format!(".{}.lock", runtime.record.session_id))
                .exists(),
            "registry failure must not retain generation control"
        );
        assert!(
            !scope
                .join(format!(".{}.live", runtime.record.session_id))
                .exists(),
            "registry failure must not retain activity control"
        );
        assert!(runtime.live_lease.is_none());
        fs::write(&index, original).unwrap();
        runtime
            .record
            .messages
            .push(crate::provider::Message::assistant("after registry repair"));
        runtime.commit().unwrap();
        let stored: PersistedSession =
            serde_json::from_slice(&fs::read(&envelope).unwrap()).unwrap();
        assert_eq!(
            serde_json::to_value(&stored.messages).unwrap(),
            serde_json::to_value(&runtime.record.messages).unwrap()
        );
    }

    #[test]
    fn dropping_an_uncommitted_runtime_removes_its_created_activity_control() {
        let temp = tempfile::tempdir().unwrap();
        let workspace = temp.path().to_path_buf();
        let root = temp.path().join("sessions");
        let mut runtime = runtime_for_store(store_at(&root, &workspace));
        let store = runtime.store.as_ref().unwrap();
        runtime.live_lease = store
            .acquire_live_lease(&runtime.record.session_id)
            .unwrap();
        let envelope = store.session_file(&runtime.record.session_id);
        let activity = envelope
            .parent()
            .unwrap()
            .join(format!(".{}.live", runtime.record.session_id));
        assert!(activity.exists());
        drop(runtime);
        assert!(
            !activity.exists(),
            "normal uncommitted exit leaked activity control"
        );
        assert!(!envelope.exists());
    }

    fn store_at(root: &std::path::Path, workspace: &std::path::Path) -> SessionStore {
        SessionStore::for_test_workspace(root.to_str().expect("utf-8 root"), workspace)
            .expect("build store")
    }

    /// A budget refusal must cost the process only the log line, never the later
    /// attempts: another process can reclaim sessions and the retention leg re-runs
    /// every turn, so the next turn has to probe again. Suppressing the attempt as
    /// well would report every later turn as persisted while its transcript was
    /// silently dropped, and would never notice the budget being freed.
    #[test]
    fn a_freed_budget_lets_a_later_turn_persist_again() {
        let temp = tempfile::tempdir().expect("temp workspace");
        let workspace = temp.path().to_path_buf();
        let root = temp.path().join("sessions");

        // Another live process owns a session too large to leave room for this
        // one, and holds its activity lease, so no leg may reclaim it.
        let other = store_at(&root, &workspace);
        let mut filler = PersistedSession::new(
            ProviderSessionId::new(),
            other.workspace_scope().to_string(),
            "mock-model".to_string(),
            vec![crate::provider::Message::user(&"x".repeat(64 * 1024))],
        );
        other.persist(&mut filler).expect("commit filler");
        let filler_bytes = fs::metadata(other.session_file(&filler.session_id))
            .expect("filler metadata")
            .len();
        let lease = other
            .acquire_live_lease(&filler.session_id)
            .expect("lease")
            .expect("a committed session has a scoped directory to lease in");

        let store = store_at(&root, &workspace).with_task_budget(7, filler_bytes);
        let mut runtime = runtime_for_store(store);
        runtime.record.messages = vec![crate::provider::Message::user("turn one")];
        let refused = runtime.commit();
        assert!(
            matches!(refused, Err(SessionError::BudgetExhausted { .. })),
            "the first turn must be refused while nothing may be reclaimed, got {refused:?}"
        );

        assert!(runtime.live_lease.is_none());
        let envelope = runtime
            .store
            .as_ref()
            .unwrap()
            .session_file(&runtime.record.session_id);
        let scope = envelope.parent().unwrap();
        assert!(!scope
            .join(format!(".{}.lock", runtime.record.session_id))
            .exists());
        assert!(!scope
            .join(format!(".{}.live", runtime.record.session_id))
            .exists());

        // The other process exits, which is exactly what the recovery hint tells
        // the user to arrange. Its lease dies with it.
        drop(lease);

        let generation_before_recovery = runtime.record.generation;
        let envelope = runtime
            .store
            .as_ref()
            .expect("store")
            .session_file(&runtime.record.session_id);
        runtime
            .record
            .messages
            .push(crate::provider::Message::assistant("turn two"));
        runtime
            .commit()
            .expect("a later turn must persist again once the budget has room");

        // A suppressed attempt also returns Ok, which is the silent drop this case
        // exists to catch, so the recovery has to be proved on disk and not by the
        // absence of an error.
        assert!(
            envelope.exists(),
            "the recovered turn reported success but wrote no envelope"
        );
        assert_eq!(
            runtime.record.generation,
            generation_before_recovery + 1,
            "the recovered turn must have committed, not been skipped"
        );
        let stored: PersistedSession =
            serde_json::from_slice(&fs::read(&envelope).expect("read envelope")).expect("parse");
        assert_eq!(
            stored.generation, runtime.record.generation,
            "the envelope on disk must carry the recovered turn"
        );
        assert!(
            runtime.live_lease.is_some(),
            "a committed session must hold its activity lease"
        );
    }

    #[test]
    fn a_budget_refusal_is_logged_once_and_still_retries() {
        let mut notice = PersistenceNotice::default();
        let refusal = SessionError::BudgetExhausted {
            projected_bytes: 2048,
            budget_bytes: 1024,
        };

        notice.record(&refusal);
        assert!(
            notice.budget_refusal_logged,
            "the first refusal is the one that must be logged"
        );
        // The flag is what suppresses the repeat; nothing here may suppress the
        // attempt, so the notice carries no "stop trying" state at all.
        notice.record(&refusal);
        assert!(notice.budget_refusal_logged);
    }

    /// A running session holds no session lock between turns, so its envelope clock
    /// is the only thing a sweep has to judge it by. Past the retention window that
    /// clock says "reclaimable" even though the next turn is about to run, and the
    /// turn would then commit against a missing generation and lose the work. The
    /// process-lifetime lease is what makes the sweep skip it.
    #[test]
    fn a_long_lived_runtime_survives_a_concurrent_budget_sweep() {
        let temp = tempfile::tempdir().expect("temp workspace");
        let workspace = temp.path().to_path_buf();
        let root = temp.path().join("sessions");

        let store = store_at(&root, &workspace);
        let mut runtime = runtime_for_store(store);
        runtime.record.messages = vec![crate::provider::Message::user("first turn")];
        runtime.commit().expect("first turn commits");
        let session_id = runtime.record.session_id.clone();
        let generation_before = runtime.record.generation;
        assert!(
            runtime.live_lease.is_some(),
            "the first commit must have taken the activity lease"
        );

        // The process now stays alive across the whole retention window without
        // committing, which is the case the resume-time stamp cannot cover.
        let path = runtime
            .store
            .as_ref()
            .expect("store")
            .session_file(&session_id);
        let mut planted: PersistedSession =
            serde_json::from_slice(&fs::read(&path).expect("read envelope")).expect("parse");
        let now = std::time::SystemTime::now()
            .duration_since(std::time::UNIX_EPOCH)
            .expect("system time")
            .as_millis() as u64;
        planted.updated_at_ms = now - 8 * 24 * 60 * 60 * 1000;
        fs::write(&path, serde_json::to_vec_pretty(&planted).unwrap()).expect("backdate");

        // Another process sweeps this user's sessions while the turn runs.
        let sweeper = store_at(&root, &workspace);
        sweeper
            .enforce_task_budget(&ProviderSessionId::new(), 0)
            .expect("a sweep with room to spare is not a refusal");
        assert!(
            path.exists(),
            "a sweep reclaimed the envelope of a session whose process is still running"
        );

        runtime
            .record
            .messages
            .push(crate::provider::Message::user("next turn"));
        runtime.commit().expect("the next turn must still commit");
        assert_eq!(
            runtime.record.generation,
            generation_before + 1,
            "the surviving envelope must carry the turn forward, not restart from a \
             Conflict-induced reload"
        );
    }

    #[test]
    fn a_transient_write_failure_does_not_stop_persistence() {
        // ENOSPC, a read-only mount or a transient I/O error can clear up while the
        // session runs, so it must not even suppress the budget notice.
        let mut notice = PersistenceNotice::default();

        notice.record(&SessionError::Io {
            operation: "write temporary file",
            path: std::path::PathBuf::from("/home/user/.copilot-shell/cosh-core/sessions"),
            message: "No space left on device (os error 28)".to_string(),
        });

        assert!(
            !notice.budget_refusal_logged,
            "a recoverable write failure is not a budget refusal and must not be \
             reported as one"
        );
    }

    /// Commits a session and then rewrites its authoritative clock, so the
    /// envelope on disk looks like one whose last turn ended `updated_at_ms`.
    fn plant_idle_session(
        sessions_root: &std::path::Path,
        workspace: &std::path::Path,
        updated_at_ms: u64,
    ) -> ProviderSessionId {
        let store = SessionStore::for_test_workspace(
            sessions_root.to_str().expect("utf-8 root"),
            workspace,
        )
        .expect("build store");
        let mut envelope = PersistedSession::new(
            ProviderSessionId::new(),
            store.workspace_scope().to_string(),
            "mock-model".to_string(),
            vec![crate::provider::Message::user("before the idle gap")],
        );
        store
            .persist(&mut envelope)
            .expect("commit planted session");
        let path = store.session_file(&envelope.session_id);
        let mut planted: PersistedSession =
            serde_json::from_slice(&fs::read(&path).expect("read envelope")).expect("parse");
        planted.updated_at_ms = updated_at_ms;
        fs::write(&path, serde_json::to_vec_pretty(&planted).unwrap()).expect("backdate");
        envelope.session_id
    }

    #[test]
    fn resuming_a_long_idle_session_refreshes_its_commit_clock() {
        // C2: the resumed session is being interacted with right now, but its
        // envelope still carries the clock from before the idle gap, so another
        // process's task-budget sweep sees it as the least recently interacted
        // session and reclaims it mid-turn; the resumed turn's own commit then
        // fails with Conflict and that work is lost. Resuming must re-commit at
        // once so the clock says what is actually true.
        let temp = tempfile::tempdir().expect("temp workspace");
        let workspace = temp.path().join("workspace");
        let sessions = temp.path().join("sessions");
        fs::create_dir_all(workspace.join(".copilot-shell")).expect("create config dir");
        fs::write(
            workspace.join(".copilot-shell/config.toml"),
            format!("[session]\npersist_dir = \"{}\"\n", sessions.display()),
        )
        .expect("write project config");

        let now = std::time::SystemTime::now()
            .duration_since(std::time::UNIX_EPOCH)
            .expect("system time")
            .as_millis() as u64;
        let session_id = plant_idle_session(&sessions, &workspace, now - 8 * 24 * 60 * 60 * 1000);

        let args = CliArgs::try_parse_from([
            "cosh-core",
            "--headless",
            "--workspace",
            workspace.to_str().expect("utf-8 workspace"),
            "--resume",
            session_id.as_str(),
        ])
        .expect("parse resume args");
        let config = load_runtime_config(&args, &workspace);

        SessionRuntime::initialize(&args, &config).expect("resume must succeed");

        let store =
            SessionStore::for_test_workspace(sessions.to_str().expect("utf-8 root"), &workspace)
                .expect("build store");
        let loaded = store.load(&session_id).expect("load resumed session");
        let age_ms = now.saturating_sub(loaded.updated_at_ms);
        assert!(
            age_ms < 60_000,
            "resume left the commit clock {age_ms} ms old, so a concurrent budget              sweep can still reclaim the session mid-turn"
        );
    }

    #[test]
    fn resume_under_a_different_login_generation_starts_a_new_session() {
        let temp = tempfile::tempdir().expect("temp workspace");
        let workspace = temp.path().join("workspace");
        let sessions = temp.path().join("sessions");
        fs::create_dir_all(workspace.join(".copilot-shell")).expect("create config dir");
        fs::write(
            workspace.join(".copilot-shell/config.toml"),
            format!("[session]\npersist_dir = \"{}\"\n", sessions.display()),
        )
        .expect("write project config");
        let store =
            SessionStore::for_test_workspace(sessions.to_str().expect("utf-8 root"), &workspace)
                .expect("build store");
        let mut envelope = PersistedSession::new(
            ProviderSessionId::new(),
            store.workspace_scope().to_string(),
            "auto".to_string(),
            vec![crate::provider::Message::user("old-generation-canary")],
        );
        envelope.auth_generation = Some(1);
        store
            .persist(&mut envelope)
            .expect("commit planted session");
        let old_id = envelope.session_id.clone();
        let old_bytes = fs::read(store.session_file(&old_id)).expect("read old envelope");

        let args = CliArgs::try_parse_from([
            "cosh-core",
            "--headless",
            "--workspace",
            workspace.to_str().expect("utf-8 workspace"),
            "--resume",
            old_id.as_str(),
        ])
        .expect("parse resume args");
        let config = load_runtime_config(&args, &workspace);

        let mismatched = SessionRuntime::initialize(&args, &config).expect("initialize");
        assert!(!mismatched.resumed);
        assert!(mismatched.record.messages.is_empty());
        assert_ne!(mismatched.record.session_id.as_str(), old_id.as_str());
        assert_eq!(
            fs::read(store.session_file(&old_id)).expect("old envelope intact"),
            old_bytes,
            "old-generation history must stay on disk untouched"
        );

        let matched = SessionRuntime::initialize(&args, &config).expect("initialize");
        assert!(
            !matched.resumed,
            "legacy OAuth history lacks a domain binding"
        );
        assert!(matched.record.messages.is_empty());
        assert_ne!(matched.record.session_id.as_str(), old_id.as_str());
    }

    #[tokio::test]
    async fn same_generation_resume_requires_the_same_local_oauth_domain() {
        use crate::provider::sysom::oauth::contract::OAuthError;
        use crate::provider::sysom::oauth::store::{OAuthSecretBackend, OAuthStore};
        struct MemoryBackend;
        impl OAuthSecretBackend for MemoryBackend {
            fn set(&self, _: &str, _: &str) -> Result<(), OAuthError> {
                Ok(())
            }
            fn get(&self, _: &str) -> Result<Option<String>, OAuthError> {
                Ok(Some("synthetic-refresh".into()))
            }
            fn delete(&self, _: &str) -> Result<(), OAuthError> {
                Ok(())
            }
        }
        let directory = tempfile::tempdir().unwrap();
        let config_directory = directory.path().join("config");
        let workspace = directory.path().join("workspace");
        fs::create_dir_all(&workspace).unwrap();
        let backend = std::sync::Arc::new(MemoryBackend);
        let oauth = OAuthStore::new(&config_directory, backend.clone());
        let client_id =
            crate::provider::sysom::oauth::contract::expected_client_id().unwrap_or("fixture-app");
        oauth
            .commit_login(
                &oauth.read_state().unwrap(),
                client_id,
                "synthetic-refresh",
                None,
            )
            .unwrap();
        let mut config = CoreConfig::default();
        config.session.persist_dir = directory
            .path()
            .join("sessions")
            .to_string_lossy()
            .into_owned();
        let store =
            SessionStore::for_test_workspace(&config.session.persist_dir, &workspace).unwrap();
        let mut record = PersistedSession::new(
            ProviderSessionId::new(),
            store.workspace_scope().into(),
            "auto".into(),
            vec![crate::provider::Message::user("old-domain-marker")],
        );
        record.auth_generation = Some(1);
        record.auth_domain = Some("different-domain".into());
        store.persist(&mut record).unwrap();
        let args = CliArgs::try_parse_from([
            "cosh-core",
            "--headless",
            "--workspace",
            workspace.to_str().unwrap(),
            "--resume",
            record.session_id.as_str(),
        ])
        .unwrap();
        let original = fs::read(store.session_file(&record.session_id)).unwrap();
        crate::auth::oauth::TEST_CONFIG_DIR
            .scope(
                config_directory,
                crate::auth::oauth::TEST_BACKEND.scope(backend, async {
                    let rejected = SessionRuntime::initialize(&args, &config).unwrap();
                    assert!(!rejected.resumed && rejected.record.messages.is_empty());
                    assert_eq!(
                        fs::read(store.session_file(&record.session_id)).unwrap(),
                        original
                    );
                    record.auth_domain = crate::auth::oauth::current_domain(&config).unwrap();
                    store.persist(&mut record).unwrap();
                    let accepted = SessionRuntime::initialize(&args, &config).unwrap();
                    assert!(accepted.resumed && accepted.record.messages.len() == 1);
                }),
            )
            .await;
    }

    #[test]
    fn restored_session_context_restores_the_auth_generation_with_history() {
        let (root, mut runtime, mut engine) = live_state_tests::background_compaction_fixture();
        runtime.record.auth_generation = Some(7);
        runtime.record.messages = vec![crate::provider::Message::user("old-auth-history")];
        runtime.restore_context(&mut engine);
        assert_eq!(engine.session_auth_generation(), Some(7));
        assert_eq!(engine.messages.len(), 1);
        assert!(engine.messages[0]
            .content
            .as_text()
            .contains("old-auth-history"));
        drop(root);
    }

    #[tokio::test]
    async fn switching_after_history_restore_rejects_before_any_provider_send() {
        struct MemoryBackend;
        impl crate::provider::sysom::oauth::store::OAuthSecretBackend for MemoryBackend {
            fn set(
                &self,
                _: &str,
                _: &str,
            ) -> Result<(), crate::provider::sysom::oauth::contract::OAuthError> {
                Ok(())
            }
            fn get(
                &self,
                _: &str,
            ) -> Result<Option<String>, crate::provider::sysom::oauth::contract::OAuthError>
            {
                Ok(Some("synthetic-refresh".into()))
            }
            fn delete(
                &self,
                _: &str,
            ) -> Result<(), crate::provider::sysom::oauth::contract::OAuthError> {
                Ok(())
            }
        }
        struct CapturingProvider(std::sync::Arc<std::sync::atomic::AtomicUsize>);
        #[async_trait::async_trait]
        impl crate::provider::ContentGenerator for CapturingProvider {
            async fn generate(
                &self,
                _: &[crate::provider::Message],
                _: &[crate::provider::ToolDeclaration],
                _: &crate::provider::GenerateConfig,
            ) -> Result<crate::provider::GenerateStream, String> {
                self.0.fetch_add(1, std::sync::atomic::Ordering::SeqCst);
                Ok(Box::pin(futures::stream::iter([
                    crate::provider::GenerateEvent::MessageEnd,
                ])))
            }
            fn cancel(&self) {}
            fn auth_generation(&self) -> Option<u64> {
                Some(2)
            }
        }
        let directory = tempfile::tempdir().unwrap();
        let backend = std::sync::Arc::new(MemoryBackend);
        let store = crate::provider::sysom::oauth::store::OAuthStore::new(
            directory.path(),
            backend.clone(),
        );
        let client =
            crate::provider::sysom::oauth::contract::expected_client_id().unwrap_or("fixture-app");
        store
            .commit_login(
                &store.read_state().unwrap(),
                client,
                "synthetic-refresh",
                None,
            )
            .unwrap();
        let (root, mut runtime, mut engine) = live_state_tests::background_compaction_fixture();
        runtime.record.auth_generation = Some(1);
        runtime.record.messages = vec![crate::provider::Message::user(
            "RESTORED_OLD_ACCOUNT_HISTORY",
        )];
        runtime.restore_context(&mut engine);
        store
            .commit_login(
                &store.read_state().unwrap(),
                client,
                "synthetic-refresh-next",
                None,
            )
            .unwrap();
        let calls = std::sync::Arc::new(std::sync::atomic::AtomicUsize::new(0));
        engine.provider = Box::new(CapturingProvider(calls.clone()));
        crate::auth::oauth::TEST_CONFIG_DIR
            .scope(
                directory.path().to_path_buf(),
                crate::auth::oauth::TEST_BACKEND.scope(backend, async {
                    let mut lines = tokio::io::BufReader::new(&b""[..]).lines();
                    let result = engine
                        .handle_user_message(
                            "new question after switch",
                            &mut lines,
                            &mut Vec::new(),
                        )
                        .await;
                    assert_eq!(
                        result.unwrap_err(),
                        "provider_access:Cosh.OAuth.GenerationChanged"
                    );
                }),
            )
            .await;
        assert_eq!(calls.load(std::sync::atomic::Ordering::SeqCst), 0);
        assert_eq!(engine.session_auth_generation(), Some(1));
        drop(root);
    }

    #[test]
    fn background_compaction_does_not_load_across_login_generations() {
        let temp = tempfile::tempdir().expect("temp workspace");
        let workspace = temp.path().join("workspace");
        let sessions = temp.path().join("sessions");
        fs::create_dir_all(workspace.join(".copilot-shell")).expect("create config dir");
        fs::write(
            workspace.join(".copilot-shell/config.toml"),
            format!("[session]\npersist_dir = \"{}\"\n", sessions.display()),
        )
        .expect("write project config");
        let store =
            SessionStore::for_test_workspace(sessions.to_str().expect("utf-8 root"), &workspace)
                .expect("build store");
        let mut envelope = PersistedSession::new(
            ProviderSessionId::new(),
            store.workspace_scope().to_string(),
            "auto".to_string(),
            vec![crate::provider::Message::user("SYNTH_MARKER_GEN1_ALPHA")],
        );
        envelope.auth_generation = Some(1);
        envelope.compaction = Some(crate::compaction::CompactionState {
            revision: 1,
            compacted_through: 1,
            summary: "SYNTH_MARKER_GEN1_ALPHA summary".to_string(),
            model: "auto".to_string(),
            prompt_version: 1,
            source_digest: "digest".to_string(),
            tokens_before: None,
            tokens_after: None,
            created_at_ms: 0,
        });
        envelope.compaction_revision = 1;
        store.persist(&mut envelope).expect("persist gen1");
        let session_id = envelope.session_id.clone();

        let args = CliArgs::try_parse_from([
            "cosh-core",
            "--headless",
            "--workspace",
            workspace.to_str().expect("utf-8 workspace"),
            "--resume",
            session_id.as_str(),
        ])
        .expect("parse resume args");
        let config = load_runtime_config(&args, &workspace);
        let mut runtime = runtime_for_store(store);
        runtime.record = runtime.store.as_ref().unwrap().load(&session_id).unwrap();
        assert!(runtime.record.was_loaded);
        assert!(runtime.record.compaction.is_some());

        let mut engine = crate::core::CoshCore::new_legacy(
            config.clone(),
            Box::new(crate::provider::mock::MockProvider::new(Vec::new())),
            crate::tool::ToolRegistry::new(),
        );
        engine.session_id = session_id.to_string();
        assert!(engine.session_auth_generation().is_none());
        runtime.refresh_background_compaction(&mut engine);
        assert!(
            engine.compaction.state().is_none(),
            "gen1 compaction must not load into an unbound/other-generation engine"
        );
        assert!(
            !format!("{:?}", engine.compaction.state()).contains("SYNTH_MARKER_GEN1_ALPHA"),
            "old-generation synthetic marker must stay out of the live compaction"
        );
    }
}
