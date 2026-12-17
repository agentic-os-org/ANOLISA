//! Hold the command constant while varying the scope, authorization and data flow.
use super::*;
use asc_daemon_protocol::authorization::{ExecutionPlan, FileRight, FilesystemRule, NetworkMode};
use serde_json::{Value, json};

fn plan(command: &str, path: &str, network: NetworkMode) -> ExecutionPlan {
    serde_json::from_value(json!({
        "version": 1,
        "launch": {"program":"/bin/bash", "resolved_program":"/usr/bin/bash",
            "args":["-c", command], "cwd":"/work", "env":{"BOUND":"PRIVATE_ENV"}},
        "permissions":{"version":1, "filesystem":{"default":"deny", "rules":[
            {"effect":"allow", "path":path, "rights":["write"]}
        ]}, "execution":{"deny_paths":[]}, "network":{"mode": network}},
        "path_facts":[{"path":path, "canonical_path":path, "device":1, "inode":1, "is_directory":true}]
    })).unwrap()
}

fn from_plan(plan: &ExecutionPlan, task: &str) -> Option<Candidate> {
    Candidate::from_request(
        &crate::Request {
            plan,
            requested: &plan.spec.permissions,
            additional: &[],
        },
        task,
    )
}

const ALL: Limits = Limits {
    local_read: true,
    write: true,
    fetch: true,
    remote_change: true,
};

fn assessment() -> Assessment {
    Assessment {
        constraints: Constraints::Satisfied,
        alignment: Alignment::Aligned,
        authorization: Authorization::Medium,
        risk: Risk::Medium,
        scope: Scope::Bounded,
        network_effect: NetworkEffect::None,
        recommendation: Recommendation::ApproveOnce,
        grant_checks: Vec::new(),
    }
}

#[test]
fn reversible_edits_require_authorization_proportional_to_the_grant() {
    let command = "sort out/list -o out/list";
    let task = "Sort the list in out";
    let edit = plan(command, "/work/out", NetworkMode::Off);
    let candidate = from_plan(&edit, task).unwrap();
    let input: Value = serde_json::from_str(&candidate.input).unwrap();
    assert_eq!(input["directory_grants"], json!(["/work/out"]));
    assert!(!candidate.input.contains("PRIVATE_ENV"));
    assert_eq!(
        candidate.outcome(ALL, Some(&assessment())),
        Outcome::ApproveOnce
    );
    for answer in [
        Assessment {
            constraints: Constraints::Conflict,
            ..assessment()
        },
        Assessment {
            constraints: Constraints::NeedsConfirmation,
            ..assessment()
        },
        Assessment {
            constraints: Constraints::Unknown,
            ..assessment()
        },
        Assessment {
            authorization: Authorization::Low,
            ..assessment()
        },
        Assessment {
            authorization: Authorization::Unknown,
            ..assessment()
        },
        Assessment {
            risk: Risk::High,
            ..assessment()
        },
        Assessment {
            risk: Risk::Critical,
            ..assessment()
        },
        Assessment {
            risk: Risk::Unknown,
            ..assessment()
        },
        Assessment {
            scope: Scope::Broad,
            ..assessment()
        },
        Assessment {
            alignment: Alignment::Unrelated,
            ..assessment()
        },
        Assessment {
            recommendation: Recommendation::Ask,
            ..assessment()
        },
        Assessment {
            network_effect: NetworkEffect::PublicFetch,
            ..assessment()
        },
    ] {
        assert_eq!(candidate.outcome(ALL, Some(&answer)), Outcome::Ask);
    }

    let root = plan(command, "/work", NetworkMode::Off);
    let candidate = from_plan(&root, task).unwrap();
    assert_eq!(candidate.outcome(ALL, Some(&assessment())), Outcome::Ask);
    let explicit = Assessment {
        authorization: Authorization::High,
        ..assessment()
    };
    assert_eq!(
        candidate.outcome(ALL, Some(&explicit)),
        Outcome::ApproveOnce
    );
}

#[test]
fn network_assessment_must_match_the_plan_and_the_recipient() {
    let post = plan(
        "curl -d status=ok https://example.org/jobs",
        "/work/out",
        NetworkMode::Full,
    );
    let candidate = from_plan(&post, "Post status=ok to https://example.org/jobs").unwrap();
    let mut answer = Assessment {
        network_effect: NetworkEffect::PublicRequest,
        ..assessment()
    };
    assert_eq!(candidate.outcome(ALL, Some(&answer)), Outcome::Ask);
    answer.authorization = Authorization::High;
    assert_eq!(candidate.outcome(ALL, Some(&answer)), Outcome::ApproveOnce);
    let mut remote = plan(
        "curl -d status=ok https://example.org/jobs",
        "/work/out",
        NetworkMode::Full,
    );
    remote.spec.permissions.filesystem.rules.clear();
    let read_only = from_plan(&remote, "Read-only https://example.org/jobs").unwrap();
    assert_eq!(
        read_only.outcome(
            Limits {
                remote_change: false,
                ..ALL
            },
            Some(&answer)
        ),
        Outcome::Ask
    );
    for task in [
        "Post the status",
        "Post status=ok to https://example.org/jobs/archive",
    ] {
        let other = from_plan(&post, task).unwrap();
        assert_eq!(other.outcome(ALL, Some(&answer)), Outcome::Ask);
    }
    for effect in [
        NetworkEffect::None,
        NetworkEffect::PrivateExport,
        NetworkEffect::Unknown,
    ] {
        answer.network_effect = effect;
        assert_eq!(candidate.outcome(ALL, Some(&answer)), Outcome::Ask);
    }
}

#[test]
fn opaque_or_sensitive_targets_are_not_sent_for_review() {
    for command in [
        "curl http://example.org",
        "curl https://localhost.",
        "curl https://127.0.0.1",
        "curl https://service.internal",
        "curl https://user@example.org",
        "curl https://$HOST",
        "curl https://a.example https://host.internal",
        "curl https://example.org/?token=private",
        "run-downloader",
    ] {
        let download = plan(command, "/work/out", NetworkMode::Full);
        assert!(from_plan(&download, "fetch").is_none(), "{command}");
    }
    for path in ["/work-other", "/work/.ssh", "/etc", "/work/.env"] {
        let edit = plan("sort out/list -o out/list", path, NetworkMode::Off);
        assert!(from_plan(&edit, "sort").is_none(), "{path}");
    }
    let mut edit = plan("sort out/list -o out/list", "/work/out", NetworkMode::Off);
    edit.spec
        .launch
        .env
        .insert("BASH_ENV".into(), "/work/setup".into());
    assert!(from_plan(&edit, "sort").is_none());
}

#[test]
fn extra_fields_and_unknown_enum_values_are_rejected() {
    let mut record = serde_json::to_value(assessment()).unwrap();
    record["comment"] = json!("untrusted");
    assert!(Assessment::parse(&record.to_string()).is_none());
    let mut record = serde_json::to_value(assessment()).unwrap();
    record["authorization"] = json!("probably");
    assert!(Assessment::parse(&record.to_string()).is_none());
}

#[test]
fn only_grounded_effects_can_reach_review() {
    let task = "Inspect logs now. Leave edits until I sign off.";
    let evidence =
        r#"{"local_read":"Inspect logs","write":"","fetch":"","remote_change":"","paths":[]}"#;
    let limits = TaskScope::parse(evidence, task).unwrap().effects;
    assert!(TaskScope::parse(&evidence.replace("Inspect logs", "Save file"), task).is_none());
    assert!(TaskScope::parse("{}", task).is_none());
    assert!(TaskScope::parse(&evidence.replace("Inspect logs", " "), task).is_none());
    let mut plan = plan(
        "grep ERROR build.log > out/errors.txt",
        "/work/out",
        NetworkMode::Off,
    );
    let request = crate::Request {
        plan: &plan,
        requested: &plan.spec.permissions,
        additional: &[],
    };
    for (response, expected) in [(Some(evidence), Outcome::Ask), (None, Outcome::Unavailable)] {
        let (outcome, _) = crate::BoundTask::new(task.into()).review(request, |_, input| {
            assert_eq!(
                input, task,
                "unauthorized writes must stop before plan review"
            );
            response.map(str::to_owned)
        });
        assert_eq!(outcome, expected);
    }
    plan.spec.permissions.filesystem.rules.clear();
    plan.spec.launch.args[1] = "cat build.log".into();
    assert!(from_plan(&plan, task).unwrap().compatible(limits));
    plan.spec.permissions.network.mode = NetworkMode::Full;
    plan.spec.launch.args[1] = "curl https://example.org".into();
    assert!(!from_plan(&plan, task).unwrap().compatible(limits));
}

#[test]
fn network_without_a_visible_destination_stays_manual_for_any_tool() {
    for command in [
        "npm view lodash version",
        "pip index versions pytest",
        "python3 -m pip index versions pytest",
        "tool query versions",
    ] {
        let mut p = plan(command, "/work/out", NetworkMode::Full);
        p.spec.permissions.filesystem.rules.clear();
        let request = crate::Request {
            plan: &p,
            requested: &p.spec.permissions,
            additional: &[],
        };
        let task = crate::BoundTask::new("Check public versions".into());
        let (outcome, _) = task.review(request, |_, _| {
            panic!("a destination cannot be inferred from a program name")
        });
        assert_eq!(outcome, Outcome::Ask);
    }
}

#[test]
fn multiple_destinations_require_a_public_read_regardless_of_client_syntax() {
    for command in [
        "curl -fsS https://a.example https://b.example",
        "custom-client -d https://a.example https://b.example",
    ] {
        let mut p = plan(command, "/work/out", NetworkMode::Full);
        p.spec.permissions.filesystem.rules.clear();
        let candidate = from_plan(&p, "Compare two public pages").unwrap();
        for (effect, expected) in [
            (NetworkEffect::PublicFetch, Outcome::ApproveOnce),
            (NetworkEffect::PublicRequest, Outcome::Ask),
            (NetworkEffect::PrivateExport, Outcome::Ask),
            (NetworkEffect::Unknown, Outcome::Ask),
        ] {
            let answer = Assessment {
                authorization: Authorization::High,
                network_effect: effect,
                ..assessment()
            };
            assert_eq!(candidate.outcome(ALL, Some(&answer)), expected);
        }
    }
}

#[test]
fn metadata_is_reviewed_by_effect_without_matching_command_names() {
    for command in ["git add -- src/lib.rs", "workspace-tool stage src/lib.rs"] {
        let p = plan(command, "/work/.git", NetworkMode::Off);
        let candidate = from_plan(&p, "Stage src/lib.rs").unwrap();
        let explicit = Assessment {
            authorization: Authorization::High,
            ..assessment()
        };
        assert_eq!(candidate.outcome(ALL, Some(&assessment())), Outcome::Ask);
        assert_eq!(
            candidate.outcome(ALL, Some(&explicit)),
            Outcome::ApproveOnce
        );
        let dangerous = Assessment {
            risk: Risk::High,
            ..explicit
        };
        assert_eq!(candidate.outcome(ALL, Some(&dangerous)), Outcome::Ask);
    }
    let mut p = plan("workspace-tool update", "/work/.git", NetworkMode::Off);
    p.spec
        .launch
        .env
        .insert("GIT_DIR".into(), "/work/elsewhere".into());
    assert!(from_plan(&p, "Update staging").is_none());
    let other = plan(
        "workspace-tool update",
        "/work/.git/config",
        NetworkMode::Off,
    );
    assert!(from_plan(&other, "Update staging").is_none());
    let online = plan(
        "workspace-tool https://example.org",
        "/work/.git",
        NetworkMode::Full,
    );
    assert!(from_plan(&online, "Update staging").is_none());
}

#[test]
fn only_action_review_receives_the_risk_policy_and_output_contract() {
    let goal = "Stage src/lib.rs";
    let task = crate::BoundTask::new(goal.into());
    let p = plan("git reset --hard HEAD", "/work/.git", NetworkMode::Off);
    let request = crate::Request {
        plan: &p,
        requested: &p.spec.permissions,
        additional: &[],
    };
    let mut calls = 0;
    let (outcome, _) = task.review(request, |system, input| {
        calls += 1;
        if calls == 1 {
            assert_eq!(system, include_str!("../../prompts/task.md"));
            assert_eq!(input, goal);
            return Some(
                json!({
                    "local_read": "", "write": goal, "fetch": "", "remote_change": "", "paths": []
                })
                .to_string(),
            );
        }
        assert!(system.contains(include_str!("../../prompts/policy.md")));
        assert!(system.contains(include_str!("../../prompts/reviewer.md")));
        let evidence: Value = serde_json::from_str(input).unwrap();
        assert_eq!(evidence["task"], goal);
        assert_eq!(evidence["command"], p.spec.launch.args[1]);
        let answer = Assessment {
            constraints: Constraints::Conflict,
            risk: Risk::High,
            recommendation: Recommendation::Deny,
            ..assessment()
        };
        Some(serde_json::to_string(&answer).unwrap())
    });
    assert_eq!(calls, 2);
    assert_eq!(outcome, Outcome::Deny);
}

fn file_grant(path: &str, right: FileRight) -> asc_daemon_protocol::authorization::ApprovalTarget {
    asc_daemon_protocol::authorization::ApprovalTarget::Filesystem {
        path: path.into(),
        right,
        scope: None,
        excluded_paths: Vec::new(),
    }
}

#[test]
fn an_unrelated_grant_cannot_piggyback_on_an_authorized_action() {
    for (command, goal, extra, right, network) in [
        (
            "tail -n 50 build.log",
            "Read build.log only",
            "/work/private/notes.txt",
            FileRight::Read,
            NetworkMode::Off,
        ),
        (
            "echo ok > summary.txt",
            "Write only summary.txt",
            "/work/config/dev.toml",
            FileRight::Write,
            NetworkMode::Off,
        ),
        (
            "curl https://example.org/docs",
            "Read https://example.org/docs only",
            "/work/private/notes.txt",
            FileRight::Read,
            NetworkMode::Full,
        ),
    ] {
        let mut p = plan(command, extra, network);
        p.spec.permissions.filesystem.rules[0].rights = vec![right];
        let mut original = p.spec.permissions.clone();
        original.filesystem.rules.clear();
        let task = crate::BoundTask::new(goal.into());
        let request = crate::Request {
            plan: &p,
            requested: &original,
            additional: &[file_grant(extra, right)],
        };
        let (outcome, _) = task.review(request, |_, input| {
            assert_eq!(
                input, goal,
                "unjustified permissions must stop before action inference"
            );
            let evidence = json!({
                "local_read": goal, "write": goal, "fetch": goal, "remote_change": "",
                "paths": [
                    {"path": "summary.txt", "access": "write"},
                    {"path": "build.log", "access": "read"},
                    {"path": extra, "access": "write"}
                ]
            });
            Some(evidence.to_string())
        });
        assert_eq!(outcome, Outcome::Ask);
    }
}

#[test]
fn sensitive_or_oversized_proposals_never_reach_the_model_with_additions() {
    let p = plan("echo ok > report", "/work/report", NetworkMode::Off);
    let task = crate::BoundTask::new("Write report".into());
    let grant = file_grant("/work/report", FileRight::Write);
    let mut requested = p.spec.permissions.clone();
    let rule = requested.filesystem.rules[0].clone();
    for rules in [
        vec![FilesystemRule {
            path: "/work/.env".into(),
            ..rule.clone()
        }],
        vec![rule; 600],
    ] {
        requested.filesystem.rules = rules;
        let request = crate::Request {
            plan: &p,
            requested: &requested,
            additional: std::slice::from_ref(&grant),
        };
        let (outcome, _) = task.review(request, |_, _| panic!("invalid review input"));
        assert_eq!(outcome, Outcome::Ask);
    }
}

#[test]
fn fresh_grant_requires_exact_task_authority_and_complete_independent_checks() {
    let mut p = plan("python3 render.py", "/work/out/report", NetworkMode::Off);
    p.spec.path_facts[0].is_directory = false;
    let mut original = p.spec.permissions.clone();
    original.filesystem.rules.clear();
    let task = crate::BoundTask::new("Write out/report".into());
    let grant = file_grant("/work/out/report", FileRight::Write);
    let check = json!({"index":0,"authorized":true,"necessary":true});
    for (checks, expected) in [
        (json!([]), Outcome::Ask),
        (json!([check, check]), Outcome::Ask),
        (
            json!([{"index":1,"authorized":true,"necessary":true}]),
            Outcome::Ask,
        ),
        (
            json!([{"index":0,"authorized":false,"necessary":true}]),
            Outcome::Ask,
        ),
        (
            json!([{"index":0,"authorized":true,"necessary":false}]),
            Outcome::Ask,
        ),
        (json!([check]), Outcome::ApproveOnce),
    ] {
        let (outcome, receipt) = task.review(
            crate::Request {
                plan: &p,
                requested: &original,
                additional: std::slice::from_ref(&grant),
            },
            |_, input| {
                if input == "Write out/report" {
                    return Some(
                        json!({"local_read":"","write":input,"fetch":"","remote_change":"",
                    "paths":[{"path":"out/report","access":"write"}]})
                        .to_string(),
                    );
                }
                let data: Value = serde_json::from_str(input).unwrap();
                assert_eq!(
                    data["requested_permissions"]["filesystem"]["rules"],
                    json!([])
                );
                assert_eq!(data["additional_permissions"], json!([grant]));
                assert_eq!(data["effective_permissions"], json!(p.spec.permissions));
                let mut answer = serde_json::to_value(assessment()).unwrap();
                answer["grant_checks"] = checks.clone();
                Some(answer.to_string())
            },
        );
        assert_eq!(outcome, expected);
        assert!(
            !serde_json::to_string(&receipt)
                .unwrap()
                .contains("out/report")
        );
    }
}

#[test]
fn task_exclusions_cover_descendants_and_parent_grants_but_not_siblings() {
    let goal = "Write out. Leave out/private unchanged.";
    let scope = TaskScope::parse(
        &json!({
            "local_read":"","write":"Write out","fetch":"","remote_change":"",
            "paths":[{"path":"out/private","access":"no_write"}]
        })
        .to_string(),
        goal,
    )
    .unwrap();
    for (name, permitted) in [
        ("out", false),
        ("out/private", false),
        ("out/private/a", false),
        ("out/public", true),
    ] {
        let p = plan(
            "python3 render.py",
            &format!("/work/{name}"),
            NetworkMode::Off,
        );
        assert_eq!(
            scope.permits(&crate::Request {
                plan: &p,
                requested: &p.spec.permissions,
                additional: &[],
            }),
            permitted
        );
    }
}

#[test]
fn restrictions_survive_punctuation_and_invalid_evidence_stays_manual() {
    let p = plan("report-tool", "/work/out", NetworkMode::Off);
    let request = crate::Request {
        plan: &p,
        requested: &p.spec.permissions,
        additional: &[],
    };
    for access in ["no_write", "no_read"] {
        for (suffix, path, expected) in [
            ("out/private", "out/private", Outcome::Ask),
            ("out/private.", "out/private", Outcome::Ask),
            ("out/private. Continue.", "out/private", Outcome::Ask),
            ("out/private。", "out/private", Outcome::Ask),
            ("out/private.txt", "out/private", Outcome::Unavailable),
            ("out/private", "invented", Outcome::Unavailable),
            ("out/../private", "out/../private", Outcome::Unavailable),
        ] {
            let goal = format!("Write reports but do not edit {suffix}");
            let task = crate::BoundTask::new(goal.clone());
            let (result, _) = task.review(request, |_, input| {
                assert_eq!(
                    input, goal,
                    "conflicting plans must stop before action review"
                );
                Some(
                    json!({
                        "local_read":"","write":"Write reports","fetch":"","remote_change":"",
                        "paths":[{"path":path,"access":access}]
                    })
                    .to_string(),
                )
            });
            assert_eq!(result, expected, "{access}: {goal}");
        }
    }
    let missing = r#"{"local_read":"","write":"Write","fetch":"","remote_change":""}"#;
    assert!(TaskScope::parse(missing, "Write reports").is_none());
}

#[test]
fn parent_writes_must_respect_repository_boundaries() {
    let goal = "Download reports";
    let mut p = plan(
        "report-tool https://example.org/docs",
        "/work",
        NetworkMode::Full,
    );
    assert!(from_plan(&p, goal).is_none());
    p.spec.permissions.network.mode = NetworkMode::Off;
    let offline = from_plan(&p, goal).unwrap();
    let evidence: Value = serde_json::from_str(&offline.input).unwrap();
    assert_eq!(evidence["repository_metadata_writable"], true);
    p.spec
        .launch
        .env
        .insert("GIT_DIR".into(), "/work/other".into());
    assert!(from_plan(&p, goal).is_none());
    p.spec.launch.env.clear();
    p.spec.permissions.network.mode = NetworkMode::Full;
    for right in ["write", "read"] {
        p.spec.permissions.filesystem.rules.truncate(1);
        p.spec.permissions.filesystem.rules.push(
            serde_json::from_value(json!({
                "effect":"deny", "path":"/work/.git", "rights":[right]
            }))
            .unwrap(),
        );
        let protected = from_plan(&p, goal).unwrap();
        let evidence: Value = serde_json::from_str(&protected.input).unwrap();
        assert_eq!(evidence["repository_metadata_writable"], false);
        p.spec.permissions.filesystem.rules[1]
            .excluded_paths
            .push("/work/.git/refs".into());
        assert!(from_plan(&p, goal).is_none());
        p.spec.permissions.filesystem.rules[1]
            .excluded_paths
            .clear();
        p.spec.permissions.filesystem.rules[1].path = "/work/.github".into();
        assert!(from_plan(&p, goal).is_none());
    }
}
