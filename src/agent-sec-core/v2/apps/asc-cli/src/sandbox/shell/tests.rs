use super::*;
use asc_daemon_protocol::authorization::{
    ApprovalRequirement, ApprovalTarget, BackendSelection, FilesystemDefault,
    FilesystemPermissions, FilesystemRule, NetworkPermissions, OsPermissionSet, RuleEffect,
};

fn decision(verdict: DecisionVerdict) -> Decision {
    Decision {
        decision_id: "decision-1".into(),
        request_id: "request-1".into(),
        execution_id: "execution-1".into(),
        request_digest: "0".repeat(64),
        policy_version: "policy-1".into(),
        expires_at: 0,
        principal: AgentPrincipal {
            agent_type: Some("pi".into()),
        },
        launch: CommandRequest {
            program: "/bin/bash".into(),
            resolved_program: "/bin/bash".into(),
            args: vec!["-c".into(), "echo ok".into()],
            cwd: "/tmp".into(),
        },
        verdict,
        effective_permissions: None,
        reason: String::new(),
        permission_removals: vec![],
        approval_requirements: Vec::new(),
        warnings: Vec::new(),
        require_files: Vec::new(),
    }
}

fn rule(effect: RuleEffect, path: &str, rights: &[FileRight]) -> FilesystemRule {
    FilesystemRule {
        effect,
        path: path.into(),
        rights: rights.to_vec(),
        excluded_paths: Vec::new(),
    }
}

fn permissions(rules: Vec<FilesystemRule>, network: NetworkMode) -> OsPermissionSet {
    OsPermissionSet {
        version: 1,
        filesystem: FilesystemPermissions {
            default: FilesystemDefault::Deny,
            rules,
        },
        execution: asc_daemon_protocol::authorization::ExecutionPermissions::default(),
        network: NetworkPermissions { mode: network },
    }
}

#[test]
fn approval_details_requires_effective_permissions() {
    let error = approval_details(&decision(DecisionVerdict::StepUp), true).unwrap_err();
    match error {
        SandboxError::Execution(message) => {
            assert!(message.contains("effective permissions"), "{message}");
        }
        other => panic!("unexpected error: {other}"),
    }
}

#[test]
fn approval_details_renders_requirement_targets_exclusions_reasons_and_reserves_command_cwd() {
    let mut value = decision(DecisionVerdict::StepUp);
    value.effective_permissions = Some(permissions(
        vec![rule(RuleEffect::Allow, "/work", &[FileRight::Write])],
        NetworkMode::Full,
    ));
    value.reason = "  policy requires review  ".into();
    value.approval_requirements = vec![
        ApprovalRequirement {
            target: ApprovalTarget::Filesystem {
                scope: None,
                path: "/work".into(),
                right: FileRight::Write,
                excluded_paths: vec!["/work/.git".into(), "/work/secret".into()],
            },
            message: Some(" write project files ".into()),
        },
        ApprovalRequirement {
            target: ApprovalTarget::Filesystem {
                scope: None,
                path: "/read-only".into(),
                right: FileRight::Read,
                excluded_paths: vec![],
            },
            message: None,
        },
        ApprovalRequirement {
            target: ApprovalTarget::Network,
            message: Some("reach package registry".into()),
        },
        ApprovalRequirement {
            target: ApprovalTarget::Execution {
                original_request: true,
            },
            message: Some("confirm original request".into()),
        },
    ];
    value.launch.args = vec!["-c".into(), format!("echo \u{1b}{}", "x".repeat(800))];
    value.launch.cwd = format!("/{}", "d".repeat(400));

    let (reason, requested) = approval_details(&value, true).unwrap();
    assert!(reason.chars().count() <= MAX_APPROVAL_REASON_CHARS);
    assert!(reason.contains("Policy reason: policy requires review"));
    assert!(reason.contains("Approval detail (original request): confirm original request"));
    assert!(reason.contains("write \"/work\""));
    assert!(reason.contains("excluding \"/work/.git\""));
    assert!(reason.contains("excluding \"/work/secret\""));
    assert!(reason.contains("reason: write project files"));
    assert!(reason.contains("read \"/read-only\""));
    assert!(reason.contains("reason: Policy requires explicit confirmation."));
    assert!(reason.contains("Network access (any host or port)"));
    assert!(reason.contains("reason: reach package registry"));
    assert!(reason.contains(r#"Executable: "/bin/bash""#));
    assert!(reason.contains(&format!(
        r#"Arguments: ["/bin/bash", "-c", {:?}]"#,
        value.launch.args[1]
    )));
    assert!(reason.contains(&format!("\nWorking directory: {:?}", value.launch.cwd)));
    assert!(!reason.contains('\u{1b}'));
    let filesystem = requested.get("filesystem").unwrap();
    assert_eq!(
        filesystem,
        &vec![
            "read \"/read-only\" - Policy requires explicit confirmation.".to_owned(),
            "write \"/work\" excluding \"/work/.git\" excluding \"/work/secret\" - write project files"
                .to_owned(),
        ]
    );
    assert_eq!(
        requested.get("network").unwrap(),
        &vec!["full - reach package registry".to_owned()]
    );

    // Long policy text cannot displace the command or working directory suffix.
    value.reason = "r".repeat(4000);
    let (reason, _) = approval_details(&value, true).unwrap();
    assert_eq!(reason.chars().count(), MAX_APPROVAL_REASON_CHARS);
    assert!(reason.contains("\nExecutable: "));
    assert!(reason.ends_with(&format!("\nWorking directory: {:?}", value.launch.cwd)));
}

#[test]
fn approval_preserves_unicode_tails_and_argument_boundaries_or_refuses_to_ask() {
    let mut value = decision(DecisionVerdict::StepUp);
    value.effective_permissions = Some(permissions(vec![], NetworkMode::Off));
    value.launch.cwd = format!("/{}", "d".repeat(300));
    let command = format!("echo {}-first", "文".repeat(1500));
    value.launch.args[1] = command.clone();
    let first = approval_details(&value, true).unwrap().0;
    assert!(first.contains(&command));
    assert!(first.contains(&value.launch.cwd));
    value.launch.args[1] = command.replace("-first", "-second");
    let second = approval_details(&value, true).unwrap().0;
    assert!(second.contains("-second"));
    assert_ne!(first, second);

    let suffix_len = second[second.find("\nExecutable: ").unwrap()..]
        .chars()
        .count();
    value.launch.args[1].push_str(&"文".repeat(MAX_APPROVAL_REASON_CHARS - suffix_len));
    let exact = approval_details(&value, true).unwrap().0;
    assert_eq!(exact.chars().count(), MAX_APPROVAL_REASON_CHARS);
    assert!(exact.contains(&value.launch.args[1]));
    value.launch.args[1].push('文');
    assert!(approval_details(&value, true).is_err());

    value.launch.args = vec!["alpha beta".into()];
    let one_arg = approval_details(&value, true).unwrap().0;
    value.launch.args = vec!["alpha".into(), "beta".into()];
    assert_ne!(one_arg, approval_details(&value, true).unwrap().0);
    value.launch.cwd = format!("/{}", "w".repeat(MAX_APPROVAL_REASON_CHARS));
    assert!(approval_details(&value, true).is_err());
}

#[test]
fn approval_details_correlates_pdp_multi_resource_and_nested_exclusions() {
    let mut value = decision(DecisionVerdict::StepUp);
    value.effective_permissions = Some(permissions(
        vec![
            rule(RuleEffect::Allow, "/work/input", &[FileRight::Read]),
            rule(RuleEffect::Allow, "/work/output", &[FileRight::Write]),
        ],
        NetworkMode::Full,
    ));
    value.approval_requirements = vec![
        ApprovalRequirement {
            target: ApprovalTarget::Filesystem {
                scope: None,
                path: "/work/input".into(),
                right: FileRight::Read,
                excluded_paths: vec![],
            },
            message: Some("Customer data".into()),
        },
        ApprovalRequirement {
            target: ApprovalTarget::Filesystem {
                scope: None,
                path: "/work/output".into(),
                right: FileRight::Write,
                excluded_paths: vec![],
            },
            message: Some("Shared reports".into()),
        },
        ApprovalRequirement {
            target: ApprovalTarget::Network,
            message: Some("Host networking".into()),
        },
    ];

    let (reason, requested) = approval_details(&value, true).unwrap();
    assert!(reason.contains("read \"/work/input\""));
    assert!(reason.contains("read \"/work/input\"\n  reason: Customer data"));
    assert!(reason.contains("write \"/work/output\""));
    assert!(reason.contains("write \"/work/output\"\n  reason: Shared reports"));
    assert!(reason.contains("Network access (any host or port)"));
    assert!(reason.contains("reason: Host networking"));
    assert_eq!(
        requested.get("filesystem").unwrap(),
        &vec![
            "read \"/work/input\" - Customer data".to_owned(),
            "write \"/work/output\" - Shared reports".to_owned(),
        ]
    );
    assert_eq!(
        requested.get("network").unwrap(),
        &vec!["full - Host networking".to_owned()]
    );

    value.effective_permissions = Some(permissions(
        vec![rule(RuleEffect::Allow, "/work", &[FileRight::Write])],
        NetworkMode::Off,
    ));
    value.approval_requirements = vec![ApprovalRequirement {
        target: ApprovalTarget::Filesystem {
            scope: None,
            path: "/work".into(),
            right: FileRight::Write,
            excluded_paths: vec!["/work/input".into()],
        },
        message: Some("Review workspace writes".into()),
    }];
    let (reason, requested) = approval_details(&value, true).unwrap();
    assert!(reason.contains("write \"/work\""));
    assert!(reason.contains("excluding \"/work/input\""));
    assert!(reason.contains("reason: Review workspace writes"));
    assert_eq!(
        requested.get("filesystem").unwrap(),
        &vec!["write \"/work\" excluding \"/work/input\" - Review workspace writes".to_owned()]
    );
}

#[test]
fn approval_details_omits_empty_sections_and_handles_empty_requirements() {
    let mut value = decision(DecisionVerdict::StepUp);
    value.effective_permissions = Some(permissions(Vec::new(), NetworkMode::Off));
    value.reason = "   ".into();
    value.launch.program = "env".into();
    value.launch.resolved_program = "/usr/bin/env".into();
    value.launch.args = vec!["FOO=1".into(), "ls".into()];
    value.launch.cwd = format!("/{}", "d".repeat(300));

    let (reason, requested) = approval_details(&value, true).unwrap();
    assert!(!reason.contains("Policy reason:"));
    assert!(reason.contains("Security policy requires one-time approval for this call."));
    assert!(reason.contains(r#"Executable: "/usr/bin/env""#));
    assert!(reason.contains(r#"Arguments: ["env", "FOO=1", "ls"]"#));
    assert!(!requested.contains_key("filesystem"));
    assert_eq!(requested.get("network").unwrap(), &vec!["off".to_owned()]);
}

fn file_approval(path: String, excluded_paths: Vec<String>) -> ApprovalRequirement {
    ApprovalRequirement {
        target: ApprovalTarget::Filesystem {
            scope: None,
            path,
            right: FileRight::Write,
            excluded_paths,
        },
        message: Some("confirm write".into()),
    }
}

#[test]
fn network_approval_labels_private_cwd_without_requesting_host_read() {
    let mut value = decision(DecisionVerdict::StepUp);
    value.launch.cwd = "/work".into();
    value.approval_requirements = vec![ApprovalRequirement {
        target: ApprovalTarget::Network,
        message: None,
    }];
    let mut effective = permissions(vec![], NetworkMode::Full);
    effective.execution.cwd_entry = Some(value.launch.cwd.clone());
    value.effective_permissions = Some(effective);
    value.reason = "x".repeat(MAX_APPROVAL_REASON_CHARS);
    for explain in [true, false] {
        let (reason, requested) = approval_details(&value, explain).unwrap();
        assert!(reason.ends_with(r#"Private working directory: "/work""#));
        assert!(reason.chars().count() <= MAX_APPROVAL_REASON_CHARS);
        assert!(requested.contains_key("network"));
        assert!(!requested.contains_key("filesystem"));
    }
}

#[test]
fn approval_distinguishes_private_cwd_entry_from_host_read() {
    let mut value = decision(DecisionVerdict::StepUp);
    value.launch.cwd = "/work".into();
    value.approval_requirements = vec![
        ApprovalRequirement {
            target: ApprovalTarget::Filesystem {
                scope: None,
                path: value.launch.cwd.clone(),
                right: FileRight::Read,
                excluded_paths: vec![],
            },
            message: Some("Enter workspace".into()),
        },
        file_approval("/work/out".into(), vec![]),
    ];
    for (grant, expected) in [
        (None, r#"enter private working directory "/work""#),
        (
            Some(("/work", FileRight::Read)),
            r#"read host directory "/work""#,
        ),
        (
            Some(("/", FileRight::Write)),
            r#"read host directory "/work""#,
        ),
    ] {
        let mut rules = vec![rule(RuleEffect::Allow, "/work/out", &[FileRight::Write])];
        if let Some((path, right)) = grant {
            rules.push(rule(RuleEffect::Allow, path, &[right]));
        }
        let mut effective = permissions(rules, NetworkMode::Off);
        effective.execution.cwd_entry = Some(value.launch.cwd.clone());
        value.effective_permissions = Some(effective);
        let (reason, requested) = approval_details(&value, true).unwrap();
        assert!(reason.contains(&format!("\n{expected}\n")), "{reason}");
        let label = if grant.is_none() {
            "Private working directory"
        } else {
            "Working directory"
        };
        assert!(reason.ends_with(&format!("\n{label}: {:?}", value.launch.cwd)));
        assert_eq!(
            requested["filesystem"],
            [
                format!("{expected} - Enter workspace"),
                r#"write "/work/out" - confirm write"#.to_owned(),
            ]
        );
        let (_, compact) = approval_details(&value, false).unwrap();
        assert_eq!(compact["filesystem"][0], expected);
    }
}

#[test]
fn approval_spills_complete_targets_and_exclusions_into_the_reason() {
    let mut value = decision(DecisionVerdict::StepUp);
    value.effective_permissions = Some(permissions(Vec::new(), NetworkMode::Off));
    value.reason = "r".repeat(5000);
    value.approval_requirements = (0..34)
        .map(|i| {
            file_approval(
                format!("/work/{i:02}"),
                vec![format!("/work/{i:02}/private")],
            )
        })
        .collect();
    let shared = format!("/{}", "p".repeat(520));
    let long_path = format!("{shared}/target");
    let long_exclusion = format!("{long_path}/excluded");
    value.approval_requirements.push(file_approval(
        long_path.clone(),
        vec![long_exclusion.clone()],
    ));
    let (reason, requested) = approval_details(&value, true).unwrap();
    let entries = &requested["filesystem"];
    assert_eq!(entries.len(), MAX_APPROVAL_ENTRIES);
    assert!(reason.contains(&format!("write {long_path:?} excluding {long_exclusion:?}")));
    for i in 0..34 {
        let row = format!("write \"/work/{i:02}\" excluding \"/work/{i:02}/private\"");
        assert!(
            entries.iter().any(|e| e.starts_with(&row)) || reason.contains(&row),
            "{row}"
        );
    }
    assert!(reason.contains(r#"Arguments: ["/bin/bash", "-c", "echo ok"]"#));
    assert!(reason.contains(r#"Working directory: "/tmp""#));
    assert!(reason.chars().count() <= MAX_APPROVAL_REASON_CHARS);
    assert!(
        entries
            .iter()
            .all(|e| e.chars().count() <= MAX_APPROVAL_ENTRY_CHARS)
    );
    assert_eq!(
        entries
            .iter()
            .collect::<std::collections::BTreeSet<_>>()
            .len(),
        entries.len()
    );
    assert!(!reason.contains("more approval targets"));
}

#[test]
fn permission_budget_preserves_unicode_and_drops_explanations_before_scope() {
    let mut value = decision(DecisionVerdict::StepUp);
    value.effective_permissions = Some(permissions(Vec::new(), NetworkMode::Off));
    let path = format!("/{}", "文".repeat(MAX_APPROVAL_ENTRY_CHARS - 9));
    value.approval_requirements = vec![file_approval(path.clone(), vec![])];
    let (_, requested) = approval_details(&value, true).unwrap();
    assert_eq!(requested["filesystem"], [format!("write {path:?}")]);
    value.approval_requirements = vec![file_approval(format!("{path}文"), vec![])];
    let (text, requested) = approval_details(&value, true).unwrap();
    assert!(text.contains(&format!("write \"{path}文\"")));
    assert!(!requested.contains_key("filesystem"));

    // A full set of multibyte explanations can fit AW's character limits
    // but exceed the CLI transport. Keep every path in the compact reply.
    value.approval_requirements = (0..32)
        .map(|i| {
            let mut item = file_approval(format!("/work/{i}"), vec![]);
            item.message = Some("🧪".repeat(460));
            item
        })
        .collect();
    let reply = approval_reply(&value).unwrap();
    let entries = reply["requested_permissions"]["filesystem"]
        .as_array()
        .unwrap();
    assert_eq!(entries.len(), 32);
    for i in 0..32 {
        assert!(entries.contains(&serde_json::json!(format!("write \"/work/{i}\""))));
    }
    assert!(serde_json::to_vec(&reply).unwrap().len() < MAX_APPROVAL_REPLY_BYTES);
    assert!(reply["reason"].as_str().unwrap().contains("echo ok"));
    value.approval_requirements = (0..32)
        .map(|i| file_approval(format!("/{i}{}", "🧪".repeat(460)), vec![]))
        .collect();
    assert!(approval_reply(&value).is_err());
}

#[test]
fn approval_escapes_paths_and_discloses_rules_when_provenance_is_missing() {
    let mut value = decision(DecisionVerdict::StepUp);
    let mut grant = rule(RuleEffect::Allow, "/a\nb", &[FileRight::Write]);
    grant.excluded_paths.push("/a\nb/\"secret\"".into());
    value.effective_permissions = Some(permissions(
        vec![grant, rule(RuleEffect::Deny, "/work", &[FileRight::Read])],
        NetworkMode::Full,
    ));
    let (text, requested) = approval_details(&value, true).unwrap();
    assert!(text.contains("Security policy requires one-time approval"));
    assert_eq!(requested["network"], ["full"]);
    assert_eq!(
        requested["filesystem"],
        [
            r#"allow write "/a\nb" excluding "/a\nb/\"secret\"""#,
            r#"deny read "/work""#,
        ]
    );
}

#[test]
fn helper_formatting_covers_verdicts_commands_networks_and_bounds() {
    for (verdict, name) in [
        (DecisionVerdict::Allow, "allow"),
        (DecisionVerdict::Deny, "deny"),
        (DecisionVerdict::Modify, "modify"),
        (DecisionVerdict::StepUp, "step_up"),
        (DecisionVerdict::Defer, "defer"),
    ] {
        assert_eq!(verdict_name(verdict), name);
    }
    assert_eq!(
        shell_argv(&CommandRequest {
            program: "/bin/bash".into(),
            resolved_program: "/bin/bash".into(),
            args: vec!["-c".into(), "echo hi".into()],
            cwd: "/tmp".into(),
        }),
        r#"["/bin/bash", "-c", "echo hi"]"#
    );
    assert_eq!(
        shell_argv(&CommandRequest {
            program: "/bin/bash".into(),
            resolved_program: "/bin/bash".into(),
            args: vec!["-c".into()],
            cwd: "/tmp".into(),
        }),
        r#"["/bin/bash", "-c"]"#
    );
    assert_eq!(
        network_name(&permissions(Vec::new(), NetworkMode::Off)),
        "off"
    );
    assert_eq!(
        network_name(&permissions(Vec::new(), NetworkMode::Full)),
        "full"
    );
    assert_eq!(sanitize_text("\u{7}\n\t\rplain"), "?\n\t\rplain");
    assert_eq!(sanitize_entry("\u{7}\n\tplain"), "?  plain");
    assert_eq!(sanitize_entry(" \n\t "), "unspecified");
}

#[cfg(target_os = "linux")]
fn root_child() -> bool {
    if rustix::process::geteuid().is_root() {
        return true;
    }
    if !std::process::Command::new("sudo")
        .args(["-n", "true"])
        .status()
        .is_ok_and(|status| status.success())
    {
        eprintln!("skipped: passwordless sudo is unavailable");
        return false;
    }
    let mut child = std::process::Command::new("sudo");
    child.args(["-n", "env"]);
    if let Some(profile) = std::env::var_os("LLVM_PROFILE_FILE") {
        let mut assignment = std::ffi::OsString::from("LLVM_PROFILE_FILE=");
        assignment.push(profile);
        child.arg(assignment);
    }
    let test = std::thread::current().name().unwrap().to_owned();
    let output = child
        .arg(std::env::current_exe().unwrap())
        .args(["--exact", &test, "--nocapture"])
        .output()
        .unwrap();
    assert!(
        output.status.success(),
        "root child failed: {test}\n{}{}",
        String::from_utf8_lossy(&output.stdout),
        String::from_utf8_lossy(&output.stderr)
    );
    assert!(String::from_utf8_lossy(&output.stdout).contains("1 passed; 0 failed"));
    false
}

#[cfg(target_os = "linux")]
fn mock_raw_client(
    responses: Vec<serde_json::Value>,
) -> (
    tempfile::TempDir,
    DaemonAuthorizationClient,
    std::thread::JoinHandle<Vec<serde_json::Value>>,
) {
    use std::io::{BufRead as _, BufReader, Write as _};
    use std::os::unix::net::UnixListener;

    let dir = tempfile::tempdir().unwrap();
    let socket = dir.path().join("daemon.sock");
    let listener = UnixListener::bind(&socket).unwrap();
    let handle = std::thread::spawn(move || {
        let mut requests = Vec::new();
        for response in responses {
            let (mut stream, _) = listener.accept().unwrap();
            let mut line = String::new();
            BufReader::new(&mut stream).read_line(&mut line).unwrap();
            let request: serde_json::Value = serde_json::from_str(&line).unwrap();
            requests.push(request);
            writeln!(stream, "{response}").unwrap();
        }
        requests
    });
    (
        dir,
        DaemonAuthorizationClient {
            socket,
            timeout: Duration::from_secs(3),
        },
        handle,
    )
}

#[cfg(target_os = "linux")]
fn mock_client(
    replies: Vec<serde_json::Value>,
) -> (
    tempfile::TempDir,
    DaemonAuthorizationClient,
    std::thread::JoinHandle<Vec<serde_json::Value>>,
) {
    mock_raw_client(
        replies
            .into_iter()
            .map(|reply| serde_json::json!({"requestId":"fixture", "result":reply}))
            .collect(),
    )
}

#[cfg(target_os = "linux")]
struct MockBackend;

#[cfg(target_os = "linux")]
impl asc_pep_runtime::SandboxBackend for MockBackend {
    fn selection(&self) -> BackendSelection {
        BackendSelection::LinuxSandbox(
            asc_daemon_protocol::authorization::LinuxSandboxOptions::default(),
        )
    }

    fn capabilities(
        &self,
    ) -> Result<asc_daemon_protocol::authorization::BackendCapabilities, asc_pep_runtime::PepError>
    {
        Ok(asc_daemon_protocol::authorization::BackendCapabilities {
            strict_filesystem: true,
            noexec: true,
            network_off: true,
        })
    }

    fn execute_bound(
        &self,
        _spec: &asc_daemon_protocol::authorization::ExecutionSpec,
    ) -> Result<asc_daemon_protocol::authorization::ExecutionResult, asc_pep_runtime::PepError>
    {
        Err(asc_pep_runtime::PepError::Protocol(
            "unexpected execution".into(),
        ))
    }
}

#[cfg(target_os = "linux")]
fn prepared() -> (PepRuntime, PreparedInvocation) {
    let launch = prepare_launch(
        "/bin/bash",
        vec!["-c".into(), "echo ok".into()],
        &std::env::temp_dir(),
        BTreeMap::new(),
    )
    .unwrap();
    let candidate = serde_json::json!({
        "version": 1,
        "filesystem": {"default": "deny", "rules": [{"effect": "allow", "path": "/", "rights": ["read"]}]},
        "execution": {"deny_paths": []},
        "network": {"mode": "off"},
    });
    let permissions = PermissionInput::parse(&candidate.to_string())
        .unwrap()
        .with_launch_baseline(&launch)
        .unwrap();
    let request = PreparedInvocation::new(
        &AgentPrincipal {
            agent_type: Some("pi".into()),
        },
        launch,
        &permissions,
    )
    .unwrap();
    (PepRuntime::new(MockBackend), request)
}

#[cfg(target_os = "linux")]
fn bound_decision(request: &PreparedInvocation, verdict: DecisionVerdict) -> Decision {
    let now = std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .unwrap()
        .as_secs();
    Decision {
        decision_id: "decision-bound".into(),
        request_id: request.request.request_id.clone(),
        execution_id: request.request.context.execution_id.clone(),
        request_digest: request.request.digest().unwrap(),
        policy_version: "policy-1".into(),
        expires_at: now + 60,
        principal: request.request.context.agent.clone(),
        launch: request.request.context.launch.clone(),
        verdict,
        effective_permissions: Some(request.request.context.requested_permissions.clone()),
        reason: "denied by policy".into(),
        permission_removals: vec![],
        approval_requirements: Vec::new(),
        warnings: Vec::new(),
        require_files: Vec::new(),
    }
}

#[cfg(target_os = "linux")]
const DIGEST: &str = "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef";

#[cfg(target_os = "linux")]
#[test]
fn confirm_step_up_pins_decision_and_returns_requirement_details() {
    if !root_child() {
        return;
    }
    let (mut runtime, request) = prepared();
    let (_dir, client, handle) = mock_client(vec![serde_json::json!({
        "decision_id": "decision-bound",
        "authorization": null,
    })]);
    let mut value = bound_decision(&request, DecisionVerdict::StepUp);
    value.reason = "policy requires approval".into();
    value.approval_requirements = vec![ApprovalRequirement {
        target: ApprovalTarget::Filesystem {
            scope: None,
            path: "/".into(),
            right: FileRight::Read,
            excluded_paths: vec!["/secret".into()],
        },
        message: Some("confirm read".into()),
    }];
    let output = confirm(&mut runtime, &request, value, &client, DIGEST).unwrap();
    assert_eq!(output["verdict"], "step_up");
    let reason = output["reason"].as_str().unwrap();
    assert!(reason.contains("Policy reason: policy requires approval"));
    assert!(reason.contains("excluding \"/secret\""));
    assert!(reason.contains(r#"Arguments: ["/bin/bash", "-c", "echo ok"]"#));
    assert_eq!(
        output["requested_permissions"]["filesystem"][0],
        "read \"/\" excluding \"/secret\" - confirm read"
    );
    assert_eq!(output["requested_permissions"]["network"][0], "off");
    let requests = handle.join().unwrap();
    assert_eq!(requests.len(), 1);
    assert_eq!(requests[0]["method"], "authorization.claim");
    assert_eq!(requests[0]["params"]["phase"], "prepare_shell");
    assert_eq!(requests[0]["params"]["shell_input_digest"], DIGEST);
    assert_eq!(requests[0]["params"]["decision_id"], "decision-bound");
}

#[cfg(target_os = "linux")]
#[test]
fn transformed_step_up_displays_the_pinned_command_from_the_pdp() {
    use asc_daemon::authorization::PapAuthorizationPolicy;
    use asc_daemon_core::AuthorizationEvaluator;
    use asc_pap::PapService;
    use asc_policy_repository_sqlite::SqlitePolicyRepository;
    use asc_policy_types::authoring::PolicySource;
    use std::sync::Arc;

    let (runtime, request) = prepared();
    let command = format!("echo {}-final", "x".repeat(600));
    let transform = serde_json::json!({
        "verdict":"transform", "transform":{"path":"$target.args", "value":["-c",command]}
    });
    let text = format!(
        r#"
permit(principal is SecCore::Subject, action == SecCore::Action::"file.read", resource);
@advice({:?})
permit(principal is SecCore::Subject, action == SecCore::Action::"process.spawn", resource);
@advice("{{\"verdict\":\"escalate\"}}")
permit(principal is SecCore::Subject, action == SecCore::Action::"file.exec", resource);
"#,
        transform.to_string()
    );
    let pap = PapService::new(Arc::new(SqlitePolicyRepository::temporary().unwrap()));
    pap.create_policy(
        "shell",
        &PolicySource::Cedar(asc_policy_types::cedar::CedarPolicySource {
            schema: asc_policy_cedar::schema::embedded_reference(),
            text,
        }),
    )
    .unwrap();
    let now = std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .unwrap()
        .as_secs();
    let (decision, denial) = PapAuthorizationPolicy::new(pap)
        .evaluate(&request.request, now)
        .unwrap();
    assert!(denial.is_none());
    assert_eq!(
        decision.verdict,
        DecisionVerdict::StepUp,
        "{}",
        decision.reason
    );
    let plan = runtime.prepare_execution(&request, &decision).unwrap();
    let launch = &plan.spec.launch;
    assert_eq!(launch.args, ["-c", &command]);
    let expected = format!(
        "\nExecutable: {:?}\nArguments: [{:?}, {:?}, {:?}]\nWorking directory: {:?}",
        launch.resolved_program, launch.program, launch.args[0], launch.args[1], launch.cwd
    );
    let reply = approval_reply(&decision).unwrap();
    let reason = reply["reason"].as_str().unwrap();
    assert!(reason.ends_with(&expected), "{reason}");
    assert!(!reason.contains("echo ok"));
}

#[cfg(target_os = "linux")]
#[test]
fn oversized_step_up_reports_non_execution_without_preparing_a_handoff() {
    if !root_child() {
        return;
    }
    for (recorded, oversized) in [
        (true, "executable"),
        (true, "command"),
        (true, "permissions"),
        (false, "permissions"),
    ] {
        let (mut runtime, request) = prepared();
        let (_dir, client, handle) = mock_client(vec![serde_json::json!({
            "decision_id":"decision-bound", "recorded":recorded
        })]);
        let mut value = bound_decision(&request, DecisionVerdict::StepUp);
        if oversized == "executable" {
            value.launch.resolved_program =
                format!("/{}", "x".repeat(MAX_APPROVAL_REASON_CHARS - 1));
        } else if oversized == "command" {
            value.launch.args[1] = "x".repeat(MAX_APPROVAL_REASON_CHARS);
        } else {
            value.approval_requirements = (0..40)
                .map(|i| {
                    file_approval(
                        format!("/work/{i}"),
                        vec![format!("/work/{i}/{}", "p".repeat(700))],
                    )
                })
                .collect();
        }
        let error = confirm(&mut runtime, &request, value, &client, DIGEST).unwrap_err();
        if recorded {
            assert!(matches!(error, SandboxError::Execution(_)));
        } else {
            assert!(matches!(error, SandboxError::ShellDenialReceipt { .. }));
        }
        let requests = handle.join().unwrap();
        assert_eq!(requests[0]["method"], "authorization.report");
        let receipt = &requests[0]["params"];
        assert_eq!(receipt["decision_id"], "decision-bound");
        assert_eq!(receipt["result"]["started"], false);
        assert!(receipt["approval"].is_null());
    }
}

#[cfg(target_os = "linux")]
#[test]
fn preparation_distinguishes_receipt_storage_failure_from_rejection() {
    if !root_child() {
        return;
    }
    for code in ["resource_exhausted", "internal", "receipt_storage_failed"] {
        let (mut runtime, request) = prepared();
        let value = bound_decision(&request, DecisionVerdict::StepUp);
        let (_dir, client, handle) = mock_raw_client(vec![serde_json::json!({
            "requestId":"fixture", "error":{"code":code,"message":"preparation rejected"}
        })]);
        let error = confirm(&mut runtime, &request, value, &client, DIGEST).unwrap_err();
        if code == "receipt_storage_failed" {
            assert!(matches!(error, SandboxError::ShellDenialReceipt { .. }));
        } else {
            assert!(matches!(error, SandboxError::Execution(_)));
        }
        assert_eq!(
            handle.join().unwrap()[0]["params"]["phase"],
            "prepare_shell"
        );
    }
}

#[cfg(target_os = "linux")]
#[test]
fn single_allow_prepares_then_resumes_the_same_pinned_decision() {
    if !root_child() {
        return;
    }
    let (mut runtime, request) = prepared();
    let (_dir, client, handle) = mock_client(vec![
        serde_json::json!({"decision_id": "decision-bound", "authorization": null}),
        serde_json::json!({
            "decision_id": "decision-bound",
            "verdict": "ALLOW",
            "authorization": null,
        }),
    ]);
    let value = bound_decision(&request, DecisionVerdict::Allow);
    let output = single(&mut runtime, &request, value, &client, DIGEST, false).unwrap();
    assert_eq!(output, serde_json::json!({"decision_id": "decision-bound"}));
    let requests = handle.join().unwrap();
    assert_eq!(requests.len(), 2);
    assert_eq!(requests[0]["params"]["phase"], "prepare_shell");
    assert_eq!(requests[0]["params"]["shell_input_digest"], DIGEST);
    assert_eq!(requests[0]["params"]["decision_id"], "decision-bound");
    assert_eq!(requests[1]["params"]["phase"], "resume_shell");
    assert_eq!(requests[1]["params"]["shell_input_digest"], DIGEST);
    assert!(requests[1]["params"]["decision_id"].is_null());
    assert_eq!(
        requests[1]["params"]["execution_id"],
        request.request.context.execution_id
    );

    let (mut runtime, request) = prepared();
    let (_dir, client, handle) = mock_client(vec![
        serde_json::json!({"decision_id": "decision-bound", "authorization": null}),
        serde_json::json!({
            "decision_id": "decision-bound",
            "verdict": "ALLOW",
            "authorization": null,
        }),
    ]);
    let value = bound_decision(&request, DecisionVerdict::Allow);
    let output = single(&mut runtime, &request, value, &client, DIGEST, true).unwrap();
    assert_eq!(
        output,
        serde_json::json!({"verdict": "allow", "decision_id": "decision-bound"})
    );
    handle.join().unwrap();
}

#[cfg(target_os = "linux")]
#[test]
fn single_step_up_without_approval_channel_reports_failure_and_never_prepares() {
    if !root_child() {
        return;
    }
    let (mut runtime, request) = prepared();
    let (_dir, client, handle) = mock_client(vec![serde_json::json!({
        "decision_id": "decision-bound",
        "recorded": true,
    })]);
    let value = bound_decision(&request, DecisionVerdict::StepUp);
    let error = single(&mut runtime, &request, value, &client, DIGEST, true).unwrap_err();
    assert!(matches!(error, SandboxError::ShellApprovalNotBound { .. }));
    let requests = handle.join().unwrap();
    assert_eq!(requests.len(), 1);
    assert_eq!(requests[0]["method"], "authorization.report");
    assert_eq!(requests[0]["params"]["decision_id"], "decision-bound");
    assert_eq!(requests[0]["params"]["result"]["started"], false);
}

#[cfg(target_os = "linux")]
#[test]
fn single_records_unconfirmed_denial_and_preparation_failure_receipts() {
    if !root_child() {
        return;
    }
    let (mut runtime, request) = prepared();
    let (_dir, client, handle) = mock_client(vec![serde_json::json!({
        "decision_id": "decision-bound",
        "recorded": true,
    })]);
    let value = bound_decision(&request, DecisionVerdict::Deny);
    let output = blocked(&mut runtime, &request, value, &client).unwrap();
    assert_eq!(
        output,
        serde_json::json!({"verdict": "deny", "reason": "denied by policy"})
    );
    let requests = handle.join().unwrap();
    assert_eq!(requests[0]["method"], "authorization.report");
    assert_eq!(requests[0]["params"]["result"]["started"], false);

    let (mut runtime, request) = prepared();
    let (_dir, client, handle) = mock_client(vec![serde_json::json!({
        "decision_id": "decision-bound",
        "recorded": false,
    })]);
    let value = bound_decision(&request, DecisionVerdict::Defer);
    let error = blocked(&mut runtime, &request, value, &client).unwrap_err();
    assert!(matches!(error, SandboxError::ShellDenialReceipt { .. }));
    handle.join().unwrap();

    let (mut runtime, request) = prepared();
    let (_dir, client, handle) = mock_client(vec![serde_json::json!({
        "decision_id": "decision-bound",
        "recorded": true,
    })]);
    let mut value = bound_decision(&request, DecisionVerdict::Allow);
    value.launch.args.push("tampered".into());
    let error = single(&mut runtime, &request, value, &client, DIGEST, false).unwrap_err();
    assert!(matches!(error, SandboxError::Runtime(_)));
    let requests = handle.join().unwrap();
    assert_eq!(requests[0]["method"], "authorization.report");
    assert_eq!(requests[0]["params"]["decision_id"], "decision-bound");
}

#[cfg(target_os = "linux")]
#[test]
fn resume_shell_separates_missing_approval_from_communication_failures() {
    if !root_child() {
        return;
    }
    for code in ["not_found", "conflict"] {
        let (_dir, client, handle) = mock_raw_client(vec![serde_json::json!({
            "requestId": "fixture",
            "error": {"code": code, "message": "approval unavailable"}
        })]);
        let error = resume_shell(&client, &"a".repeat(64), DIGEST).unwrap_err();
        assert!(
            matches!(error, ShellResumeError::MissingApproval(ref m) if m.contains("approval unavailable"))
        );
        let requests = handle.join().unwrap();
        assert_eq!(requests[0]["params"]["phase"], "resume_shell");
        assert!(requests[0]["params"]["decision_id"].is_null());
        assert_eq!(requests[0]["params"]["execution_id"], "a".repeat(64));
    }

    let (_dir, client, handle) = mock_raw_client(vec![serde_json::json!({
        "requestId": "fixture",
        "error": {"code": "unavailable", "message": "daemon offline"}
    })]);
    let error = resume_shell(&client, &"b".repeat(64), DIGEST).unwrap_err();
    assert!(
        matches!(error, ShellResumeError::Failed(SandboxError::Execution(ref m)) if m.contains("daemon offline"))
    );
    handle.join().unwrap();

    let (_dir, client, handle) = mock_client(vec![serde_json::json!({
        "decision_id": "",
        "verdict": "STEP_UP",
        "authorization": null,
    })]);
    let error = resume_shell(&client, &"c".repeat(64), DIGEST).unwrap_err();
    assert!(matches!(
        error,
        ShellResumeError::Failed(SandboxError::Execution(_))
    ));
    handle.join().unwrap();

    let (_dir, client, handle) = mock_client(vec![serde_json::json!({
        "decision_id": "decision-bound",
        "verdict": "STEP_UP",
        "authorization": null,
    })]);
    let response = resume_shell(&client, &"d".repeat(64), DIGEST).unwrap();
    assert_eq!(response.decision_id, "decision-bound");
    assert_eq!(response.verdict, Some(DecisionVerdict::StepUp));
    handle.join().unwrap();

    let dir = tempfile::tempdir().unwrap();
    let client = DaemonAuthorizationClient {
        socket: dir.path().join("missing.sock"),
        timeout: Duration::from_millis(100),
    };
    let error = resume_shell(&client, &"e".repeat(64), DIGEST).unwrap_err();
    assert!(matches!(
        error,
        ShellResumeError::Failed(SandboxError::Execution(_))
    ));
}

#[cfg(target_os = "linux")]
#[test]
fn granted_maps_resume_errors_to_handoff_errors() {
    if !root_child() {
        return;
    }
    let invocation = "f".repeat(64);
    let (_dir, client, handle) = mock_client(vec![serde_json::json!({
        "decision_id": "decision-bound",
        "verdict": "STEP_UP",
        "authorization": null,
    })]);
    let output = granted(&client, &invocation, DIGEST).unwrap();
    assert_eq!(
        output,
        serde_json::json!({"verdict": "step_up", "decision_id": "decision-bound"})
    );
    let requests = handle.join().unwrap();
    assert_eq!(requests[0]["method"], "authorization.claim");
    assert_eq!(requests[0]["params"]["phase"], "resume_shell");
    assert!(requests[0]["params"]["decision_id"].is_null());
    assert_eq!(requests[0]["params"]["execution_id"], invocation);
    assert_eq!(requests[0]["params"]["shell_input_digest"], DIGEST);

    let (_dir, client, handle) = mock_raw_client(vec![serde_json::json!({
        "requestId": "fixture",
        "error": {"code": "receipt_storage_failed", "message": "receipt unavailable"}
    })]);
    let error = granted(&client, &invocation, DIGEST).unwrap_err();
    assert!(matches!(
        error,
        SandboxError::ShellDenialReceipt { verdict: DecisionVerdict::StepUp, ref error }
            if error.contains("receipt unavailable")
    ));
    handle.join().unwrap();

    let (_dir, client, handle) = mock_raw_client(vec![serde_json::json!({
        "requestId": "fixture",
        "error": {"code": "not_found", "message": "no approval"}
    })]);
    let error = granted(&client, &invocation, DIGEST).unwrap_err();
    assert!(matches!(error, SandboxError::ShellApprovalNotBound { .. }));
    handle.join().unwrap();

    let (_dir, client, handle) = mock_raw_client(vec![serde_json::json!({
        "requestId": "fixture",
        "error": {"code": "unavailable", "message": "daemon offline"}
    })]);
    let error = granted(&client, &invocation, DIGEST).unwrap_err();
    assert!(matches!(error, SandboxError::Execution(ref m) if m.contains("daemon offline")));
    handle.join().unwrap();

    let (_dir, client, handle) = mock_client(vec![serde_json::json!({
        "decision_id": "decision-bound",
        "authorization": null,
    })]);
    let error = granted(&client, &invocation, DIGEST).unwrap_err();
    assert!(matches!(error, SandboxError::Execution(_)));
    handle.join().unwrap();
}

#[test]
fn shell_digest_binds_the_original_input_across_approval_modes() {
    let mut input: ShellInput = serde_json::from_value(serde_json::json!({
        "command": "echo ok", "cwd": "/tmp", "agent_type": "pi",
        "invocation_id": "a".repeat(64), "input_sha256": "b".repeat(64),
        "approval": "request"
    }))
    .unwrap();
    let cwd = input.cwd.canonicalize().unwrap();
    let original = input.digest(&cwd).unwrap();
    input.approval = Some(ApprovalMode::Granted);
    assert_eq!(input.digest(&cwd).unwrap(), original);
    assert_ne!(input.digest(Path::new("/")).unwrap(), original);
    input.command.push(' ');
    assert_ne!(input.digest(&cwd).unwrap(), original);
    input.command.pop();
    input.agent_type = "hermes".into();
    assert_ne!(input.digest(&cwd).unwrap(), original);
    input.agent_type = "pi".into();
    input.input_sha256 = Some("c".repeat(64));
    assert_ne!(input.digest(&cwd).unwrap(), original);
    input.input_sha256 = None;
    assert_ne!(input.digest(&cwd).unwrap(), original);
}

#[test]
fn shell_input_accepts_all_approval_modes_and_rejects_unknown_fields() {
    let base = serde_json::json!({
        "command": "echo ok",
        "cwd": "/tmp",
        "agent_type": "pi",
        "invocation_id": "a".repeat(64),
    });
    let parse = |value: &serde_json::Value| serde_json::from_value::<ShellInput>(value.clone());
    let input = parse(&base).unwrap();
    assert!(input.approval.is_none());
    for (token, expected) in [
        ("single", ApprovalMode::Single),
        ("request", ApprovalMode::Request),
        ("granted", ApprovalMode::Granted),
    ] {
        let mut request = base.clone();
        request["approval"] = serde_json::json!(token);
        let input = parse(&request).unwrap();
        assert_eq!(input.approval, Some(expected));
    }
    let mut unknown = base;
    unknown["unexpected"] = serde_json::json!(true);
    assert!(serde_json::from_value::<ShellInput>(unknown).is_err());
}
