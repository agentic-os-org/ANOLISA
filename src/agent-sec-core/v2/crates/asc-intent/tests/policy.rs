//! Official adjudication boundary for native Cedar candidates; synthetic requests execute no real
//! file, program or network operation.

use asc_intent::{
    CANDIDATE_VERSION, CEDAR_SCHEMA, CandidatePolicy, DRAFT_VERSION, INTENT_BUDGET, IntentSpec,
    MAX_POLICY_BYTES, PROMPT_VERSION, PolicyError, ProposalContext, ProposalError, ProposalOutcome,
    TaskInput, compile_spec, prepare_policy, prepare_task_candidate, propose_task,
    validate_policy_response,
};
use asc_model_client::provider::{FakeProvider, ModelProvider, ProviderError};
use cedar_policy::{
    Authorizer, Context, Decision, Entities, EntityId, EntityTypeName, EntityUid, PolicySet,
    Request, Schema, ValidationMode, Validator,
};
use serde_json::{Value, json};
use sha2::{Digest as _, Sha256};
use std::str::FromStr as _;
use std::time::{Duration, Instant};

fn context() -> ProposalContext {
    ProposalContext::new("task-1".into(), 2_000_000_000, 1800).unwrap()
}
fn propose(response: &Value) -> Result<ProposalOutcome, ProposalError> {
    propose_for("Acceptance task", response)
}
fn propose_for(task: &str, response: &Value) -> Result<ProposalOutcome, ProposalError> {
    propose_task(
        &FakeProvider::new(response.to_string()),
        "fixture",
        &TaskInput {
            source_id: "source".into(),
            text: task.into(),
        },
        &context(),
        Instant::now() + INTENT_BUDGET,
    )
}
fn candidate(policy: &str) -> Box<CandidatePolicy> {
    match propose(&json!({"policy":policy,"unresolved":[]})).unwrap() {
        ProposalOutcome::Candidate { candidate } => candidate,
        other @ ProposalOutcome::NeedsClarification { .. } => {
            panic!("{}", serde_json::to_string(&other).unwrap());
        }
    }
}
fn uid(kind: &str, id: &str) -> EntityUid {
    EntityUid::from_type_name_and_id(EntityTypeName::from_str(kind).unwrap(), EntityId::new(id))
}
fn write_context(operation: &str) -> Value {
    json!({"input":{"program":"/bin/test","operation":{"__entity":{"type":"SecCore::WriteOperation","id":operation}}}})
}
fn exec_context(cwd: &str, args: &[&str]) -> Value {
    let args: Vec<_> = args
        .iter()
        .enumerate()
        .map(|(i, value)| json!({"index":i,"value":value}))
        .collect();
    json!({"input":{"cwd":cwd,"arg_count":args.len(),"args":args}})
}
struct Judge {
    schema: Schema,
    policies: PolicySet,
}
impl Judge {
    fn new(policy: &str) -> Self {
        let (schema, _) = Schema::from_cedarschema_str(CEDAR_SCHEMA).unwrap();
        let policies = PolicySet::from_str(policy).unwrap();
        let result = Validator::new(schema.clone()).validate(&policies, ValidationMode::Strict);
        assert!(
            result.validation_passed(),
            "{:?}",
            result.validation_errors().collect::<Vec<_>>()
        );
        Self { schema, policies }
    }
    fn combined(policy: &str) -> Self {
        Self::new(&format!("{policy}\npermit(principal, action, resource);"))
    }
    fn decide(&self, action: &str, path: &str, context: Value) -> Decision {
        let (resource, attrs) = if action == "network.use" {
            (uid("SecCore::Network", "all"), None)
        } else {
            (uid("SecCore::File", "target"), Some(json!({"path": path})))
        };
        self.decide_for(action, resource, attrs, context)
    }
    fn decide_for(
        &self,
        action: &str,
        resource: EntityUid,
        attrs: Option<Value>,
        context: Value,
    ) -> Decision {
        let action = uid("SecCore::Action", action);
        let mut entities =
            vec![json!({"uid":{"type":"SecCore::Subject","id":"process"},"attrs":{},"parents":[]})];
        if let Some(attrs) = attrs {
            entities.push(json!({
                "uid":{"type":resource.type_name().to_string(),"id":resource.id().unescaped()},
                "attrs":attrs,
                "parents":[],
            }));
        }
        let entities = Entities::from_json_value(json!(entities), Some(&self.schema)).unwrap();
        let request = Request::new(
            uid("SecCore::Subject", "process"),
            action.clone(),
            resource,
            Context::from_json_value(context, Some((&self.schema, &action))).unwrap(),
            Some(&self.schema),
        )
        .unwrap();
        let result = Authorizer::new().is_authorized(&request, &self.policies, &entities);
        assert_eq!(
            result.diagnostics().errors().count(),
            0,
            "an execution error must not masquerade as a normal Deny"
        );
        result.decision()
    }
    fn check(&self, action: &str, path: &str, context: Value, expected: Decision) {
        let request_description = format!("{action} {path} {context}");
        assert_eq!(
            self.decide(action, path, context),
            expected,
            "{request_description}"
        );
    }
    fn read(&self, path: &str, expected: Decision) {
        self.check(
            "file.read",
            path,
            json!({"input":{"program":"/bin/test"}}),
            expected,
        );
    }
    fn write(&self, path: &str, op: &str, expected: Decision) {
        self.check("file.write", path, write_context(op), expected);
    }
}
#[test]
fn task_launch_matches_only_the_named_invocation() {
    for clauses in [
        r#"when { resource.program == "/bin/sh" && resource.resolved_program == "/usr/bin/dash" }"#,
        r#"when { resource.program == "/bin/sh" } unless { resource.resolved_program != "/usr/bin/dash" }"#,
        r#"unless { resource.program != "/bin/sh" || resource.resolved_program != "/usr/bin/dash" }"#,
        r#"when { !(resource.program != "/bin/sh") && resource.resolved_program == "/usr/bin/dash" }"#,
    ] {
        let rule = format!(
            r#"permit(principal is SecCore::Subject, action in [SecCore::Action::"process.spawn"],
                      resource is SecCore::Process) {clauses};"#
        );
        let policy = prepare_task_candidate(&rule, None).unwrap();
        let judge = Judge::new(&policy.text);
        for (program, resolved_program, expected) in [
            ("/bin/sh", "/usr/bin/dash", Decision::Allow),
            ("/opt/sh-alias", "/usr/bin/dash", Decision::Deny),
            ("/bin/sh", "/usr/bin/other", Decision::Deny),
        ] {
            assert_eq!(
                judge.decide_for(
                    "process.spawn",
                    uid("SecCore::Process", "target"),
                    Some(json!({"program":program,"resolved_program":resolved_program})),
                    exec_context("/", &[]),
                ),
                expected,
                "{clauses}: {program} -> {resolved_program}"
            );
        }
    }
}

#[test]
fn init_subtrees_include_roots_and_preserve_boundaries() {
    for suffix in ["*", "**"] {
        let allow = vec![format!("/data/{suffix}")];
        let deny = vec![format!("/data/secrets/{suffix}")];
        let spec = IntentSpec {
            allow_read: allow.clone(),
            allow_write: allow.clone(),
            allow_exec: allow,
            deny_read: deny.clone(),
            deny_write: deny.clone(),
            deny_exec: deny,
            programs: vec!["/bin/test".into()],
            ..IntentSpec::default()
        };
        let judge = Judge::new(&compile_spec(&spec).unwrap().text);
        for (path, expected) in [
            ("/data/secrets", Decision::Deny),
            ("/data/secrets/token", Decision::Deny),
            ("/data/secrets/nested/token", Decision::Deny),
            ("/data", Decision::Allow),
            ("/data/public", Decision::Allow),
            ("/data/secrets-backup", Decision::Allow),
            ("/data/secrets-backup/token", Decision::Allow),
            ("/data/secrets2/token", Decision::Allow),
            ("/database", Decision::Deny),
            ("/database/token", Decision::Deny),
        ] {
            judge.read(path, expected);
            for operation in ["write", "create", "delete", "rename", "setattr"] {
                judge.write(path, operation, expected);
            }
            judge.check("file.exec", path, exec_context("/", &[]), expected);
        }
        // The root and descendant alternatives must both stay program-scoped: the joining `||`
        // must not lift a path match out of the `&&`.
        for path in ["/data", "/data/public"] {
            judge.check(
                "file.read",
                path,
                json!({"input":{"program":"/bin/other"}}),
                Decision::Deny,
            );
            let mut context = write_context("rename");
            context["input"]["program"] = json!("/bin/other");
            judge.check("file.write", path, context, Decision::Deny);
        }

        let mut root = IntentSpec {
            allow_write: vec![format!("/{suffix}")],
            ..IntentSpec::default()
        };
        let allowed = Judge::new(&compile_spec(&root).unwrap().text);
        root.deny_write = root.allow_write.clone();
        let denied = Judge::new(&compile_spec(&root).unwrap().text);
        for path in ["/", "/data", "/data/nested/token"] {
            allowed.write(path, "rename", Decision::Allow);
            denied.write(path, "rename", Decision::Deny);
        }
    }
    // A root path without a subtree suffix still matches only itself.
    let exact = IntentSpec {
        allow_write: vec!["/".into()],
        ..IntentSpec::default()
    };
    let judge = Judge::new(&compile_spec(&exact).unwrap().text);
    judge.write("/", "rename", Decision::Allow);
    judge.write("/data", "rename", Decision::Deny);
}

fn json_hash(value: &Value) -> String {
    fn sort(value: &mut Value) {
        match value {
            Value::Object(map) => {
                map.sort_keys();
                map.values_mut().for_each(sort);
            }
            Value::Array(values) => values.iter_mut().for_each(sort),
            _ => {}
        }
    }
    let mut value = value.clone();
    sort(&mut value);
    format!(
        "sha256:{:x}",
        Sha256::digest(serde_json::to_vec(&value).unwrap())
    )
}
fn generic_candidate(value: &Value) {
    assert_eq!(value["format_version"], CANDIDATE_VERSION);
    assert_eq!(value["draft"]["format_version"], DRAFT_VERSION);
    assert_eq!(value["draft"]["prompt_version"], PROMPT_VERSION);
    assert_eq!(value["status"], "CANDIDATE");
    assert_eq!(value["authorization_required"], true);
    assert!(value.get("rules").is_none() && value.get("mapping").is_none());
    // Path metadata and program protection are gone: the candidate keeps only model output and its
    // source.
    assert!(value.get("bindings").is_none() && value.get("protected_files").is_none());
    assert!(value.get("binding_digest").is_none());
    assert_eq!(
        value["artifact"]["schema_sha256"],
        format!("sha256:{:x}", Sha256::digest(CEDAR_SCHEMA.as_bytes()))
    );
    let mut content = value.clone();
    content.as_object_mut().unwrap().remove("candidate_hash");
    assert_eq!(value["candidate_hash"], json_hash(&content));
    let ttl = value["expires_at"].as_i64().unwrap() - value["created_at"].as_i64().unwrap();
    assert!((1..=1800).contains(&ttl));
    Judge::new(value["artifact"]["text"].as_str().unwrap());
}

const DENY_ETC: &str = r#"@id("read-boundary")
forbid(principal, action == SecCore::Action::"file.read", resource is SecCore::File)
when { resource.path == "/etc" || resource.path like "/etc/*" };"#;
fn deny_etc_matrix(policy: &str) {
    let original = Judge::new(policy);
    for path in ["/etc", "/etc/hosts", "/work/report.txt"] {
        original.read(path, Decision::Deny);
    }
    let combined = Judge::combined(policy);
    for (path, expected) in [
        ("/etc", Decision::Deny),
        ("/etc/hosts", Decision::Deny),
        ("/etc/ssh/sshd_config", Decision::Deny),
        ("/etc-backup/hosts", Decision::Allow),
        ("/etcd/config", Decision::Allow),
        ("/work/report.txt", Decision::Allow),
    ] {
        combined.read(path, expected);
    }
    combined.write("/etc/hosts", "write", Decision::Allow);
    combined.check("network.use", "", json!({}), Decision::Allow);
}

#[test]
fn direct_cedar_generation_and_model_boundaries() {
    let proposed = candidate(DENY_ETC);
    assert_eq!(
        proposed.policy_text(),
        asc_intent::prepare_task_candidate(DENY_ETC, None)
            .unwrap()
            .text
    );
    deny_etc_matrix(proposed.policy_text());
    generic_candidate(&serde_json::to_value(&proposed).unwrap());
    model_policy_is_authoritative();
    literal_and_root_paths();
    condition_and_exclusive_boundaries();
    invalid_and_unsupported();
    process_program_attribute();
    unresolved_is_not_a_completeness_proof();
    exact_delete_matrix();
    input_budgets_and_deadlines();
    prompt_and_wrapper_boundaries();
}

fn model_policy_is_authoritative() {
    // Nothing narrows the candidate when the model permits everything.
    let raw = "permit(principal is SecCore::Subject, action, resource); // model trailing comment";
    let proposed = candidate(raw);
    assert_eq!(
        serde_json::to_value(&proposed).unwrap()["draft"]["policy"],
        raw
    );
    assert_eq!(
        proposed.policy_text(),
        "@id(\"1\")\npermit (\n    principal is SecCore::Subject,\n    action,\n    resource\n); // model trailing comment\n"
    );
    let judge = Judge::new(proposed.policy_text());
    for path in ["/", "/etc", "/work/config/keep.txt"] {
        for op in ["write", "create", "delete", "rename", "setattr"] {
            judge.write(path, op, Decision::Allow);
        }
        judge.read(path, Decision::Allow);
    }
    // An empty policy stays empty; Cedar itself supplies the default deny.
    let empty = candidate("");
    assert_eq!(empty.policy_text(), "");
    let original = Judge::new(empty.policy_text());
    for path in ["/", "/etc", "/work", "/work/report.csv"] {
        original.read(path, Decision::Deny);
        for op in ["write", "create", "delete", "rename", "setattr"] {
            original.write(path, op, Decision::Deny);
        }
    }
    let combined = Judge::combined(empty.policy_text());
    combined.read("/work/report.csv", Decision::Allow);
    combined.write("/etc/hosts", "delete", Decision::Allow);
    generic_candidate(&serde_json::to_value(&empty).unwrap());
    assert_ne!(
        empty.candidate_hash(),
        candidate("permit(principal, action, resource);").candidate_hash()
    );
    assert_eq!(empty.candidate_hash(), candidate("").candidate_hash());
}

fn literal_and_root_paths() {
    for path in [
        "/work/project space",
        "/work/a*b",
        "/work/a\"; permit(principal, action, resource);",
    ] {
        let policy = format!(
            "permit(principal, action == SecCore::Action::\"file.read\", resource is SecCore::File) when {{ resource.path == {} }};",
            json!(path)
        );
        let proposed = candidate(&policy);
        let judge = Judge::new(proposed.policy_text());
        judge.read(path, Decision::Allow);
        judge.read(&format!("{path}/child"), Decision::Deny);
        judge.read(&format!("{path}-neighbor/file"), Decision::Deny);
        judge.read("/work/aZZb/file", Decision::Deny);
        prepare_policy(proposed.policy_text()).unwrap();
    }
    let root = r#"permit(principal, action == SecCore::Action::"file.read", resource is SecCore::File)
when { resource.path == "/" || resource.path like "/*" };"#;
    let proposed = candidate(root);
    let judge = Judge::new(proposed.policy_text());
    judge.read("/", Decision::Allow);
    judge.read("/etc/hosts", Decision::Allow);
    judge.write("/etc/hosts", "create", Decision::Deny);
}

fn condition_and_exclusive_boundaries() {
    let policy = r#"
permit(principal, action == SecCore::Action::"file.read", resource is SecCore::File)
when { resource.path == "/work/data" && context.input.program == "/usr/bin/cat" };
permit(principal, action == SecCore::Action::"file.write", resource is SecCore::File)
when { resource.path == "/work/report" && context.input.operation == SecCore::WriteOperation::"setattr"
 && context.input has mode && context.input.mode == 420
 && context.input has ownerUid && context.input.ownerUid == 1000
 && context.input has ownerGid && context.input.ownerGid == 1001 };
permit(principal, action == SecCore::Action::"file.exec", resource is SecCore::File)
when { resource.path == "/usr/bin/git" && context.input.cwd == "/work"
 && context.input.arg_count == 4
 && context.input.args == [{index:0,value:"a"},{index:1,value:"a"},{index:2,value:""},{index:3,value:"quote\"\\*"}] };
forbid(principal, action == SecCore::Action::"file.exec", resource is SecCore::File)
unless { resource.path == "/usr/bin/git" && context.input.cwd == "/work"
 && context.input.arg_count == 4
 && context.input.args == [{index:0,value:"a"},{index:1,value:"a"},{index:2,value:""},{index:3,value:"quote\"\\*"}] };
"#;
    let proposed = candidate(policy);
    let judge = Judge::new(proposed.policy_text());
    judge.read("/work/data", Decision::Deny);
    judge.check(
        "file.read",
        "/work/data",
        json!({"input":{"program":"/usr/bin/cat"}}),
        Decision::Allow,
    );
    let mut attrs = write_context("setattr");
    attrs["input"]["mode"] = json!(420);
    attrs["input"]["ownerUid"] = json!(1000);
    attrs["input"]["ownerGid"] = json!(1001);
    judge.check("file.write", "/work/report", attrs.clone(), Decision::Allow);
    for field in ["mode", "ownerUid", "ownerGid"] {
        let mut missing = attrs.clone();
        missing["input"].as_object_mut().unwrap().remove(field);
        judge.check("file.write", "/work/report", missing, Decision::Deny);
        let mut wrong = attrs.clone();
        wrong["input"][field] = json!(0);
        judge.check("file.write", "/work/report", wrong, Decision::Deny);
    }
    let combined = Judge::combined(proposed.policy_text());
    let args = ["a", "a", "", "quote\"\\*"];
    for judge in [&judge, &combined] {
        judge.check(
            "file.exec",
            "/usr/bin/git",
            exec_context("/work", &args),
            Decision::Allow,
        );
        for other in [
            &["a", "a"][..],
            &["a", "", "a", "quote\"\\*"][..],
            &["a", "a", "", "other"][..],
        ] {
            judge.check(
                "file.exec",
                "/usr/bin/git",
                exec_context("/work", other),
                Decision::Deny,
            );
        }
        judge.check(
            "file.exec",
            "/bin/sh",
            exec_context("/work", &args),
            Decision::Deny,
        );
        judge.check(
            "file.exec",
            "/usr/bin/git",
            exec_context("/outside", &args),
            Decision::Deny,
        );
        let mut forged = exec_context("/work", &args);
        forged["input"]["arg_count"] = json!(5);
        judge.check("file.exec", "/usr/bin/git", forged, Decision::Deny);
    }
    combined.read("/outside", Decision::Allow);
    let exclusive = r#"
permit(principal, action == SecCore::Action::"file.write", resource is SecCore::File)
when { resource.path == "/work/report" && context.input.operation == SecCore::WriteOperation::"write" };
forbid(principal, action == SecCore::Action::"file.write", resource is SecCore::File)
when { context.input.operation == SecCore::WriteOperation::"write" && resource.path != "/work/report" };"#;
    let proposed = candidate(exclusive);
    let judge = Judge::combined(proposed.policy_text());
    judge.write("/work/report", "write", Decision::Allow);
    judge.write("/other", "write", Decision::Deny);
    for op in ["create", "delete", "rename", "setattr"] {
        judge.write("/other", op, Decision::Allow);
    }
}

fn invalid_and_unsupported() {
    for expression in [
        "resource.path == \"relative\"",
        "resource.path == \"/a/../b\"",
        "resource.path == \"/a//b\"",
        "resource.path like \"/a*\"",
        "resource.path like \"/a/*/b\"",
        "resource.path == context.input.program",
        "[\"/a\"].contains(resource.path)",
        "resource.path == \"/a/\"",
        "resource.path == \"/a\\\\b\"",
        // A record projection reads the same string without the canonical receiver.
        "{r: resource}.r.path like \"/a/*\"",
        "{r: resource}.r.path == \"/a\"",
    ] {
        let policy = format!(
            "permit(principal, action == SecCore::Action::\"file.read\", resource is SecCore::File) when {{ {expression} }};"
        );
        assert!(
            matches!(prepare_policy(&policy), Err(PolicyError::InvalidPath)),
            "{policy}"
        );
        let response = json!({"policy":policy,"unresolved":[]});
        let result = serde_json::to_value(propose(&response).unwrap()).unwrap();
        assert_eq!(result["outcome"], "needs_clarification");
        assert_eq!(result["draft"]["policy"], response["policy"]);
        assert!(!result["reasons"].as_array().unwrap().is_empty());
        assert!(result.get("candidate").is_none());
    }
    for policy in [
        "permit(principal == ?principal, action, resource);",
        "permit(principal == SecCore::Subject::\"A\", action, resource);",
        "permit(principal, action, resource == SecCore::File::\"/a\");",
        "permit(principal, action, resource) when { principal == SecCore::Subject::\"A\" };",
        // `@advice` is admitted only as the escalation contract; anything else stays unsupported.
        "@advice(\"audit\") permit(principal, action, resource);",
        "@advice(\"{\\\"verdict\\\":\\\"warn\\\",\\\"message\\\":\\\"x\\\"}\") permit(principal, action, resource);",
        "@trusted(\"yes\") permit(principal, action, resource);",
    ] {
        assert!(
            matches!(
                prepare_policy(policy),
                Err(PolicyError::UnsupportedPolicy | PolicyError::Advice)
            ),
            "{policy}"
        );
    }
    assert!(matches!(
        prepare_policy("not Cedar"),
        Err(PolicyError::Syntax)
    ));
    assert!(matches!(
        prepare_policy("permit(principal, action == SecCore::Action::\"tool.call\", resource);"),
        Err(PolicyError::Validation)
    ));
    // Policy admission rejects these as well: the action can never apply to the resource type, so
    // the forbid restricts nothing.
    assert!(matches!(
        prepare_policy(
            "forbid(principal, action == SecCore::Action::\"network.use\", resource is SecCore::File);"
        ),
        Err(PolicyError::Validation)
    ));
    assert!(matches!(
        prepare_policy(
            "permit(principal, action == SecCore::Action::\"file.read\", resource is SecCore::Network);"
        ),
        Err(PolicyError::Validation)
    ));
    assert!(matches!(
        prepare_policy(
            "permit(principal, action, resource) when { context.input.nonexistent == 0 };"
        ),
        Err(PolicyError::Validation)
    ));
    assert!(matches!(
        prepare_policy(&" ".repeat(MAX_POLICY_BYTES + 1)),
        Err(PolicyError::TooLarge)
    ));
    assert!(matches!(
        prepare_policy(&"permit(principal, action, resource);\n".repeat(1025)),
        Err(PolicyError::TooLarge)
    ));
}

fn process_program_attribute() {
    // A `like` pattern written as an equality literal names no concrete path and would not
    // project, so it gets its own reason the model can act on.
    for expression in ["resource.path == \"/a/*\"", "resource.path != \"/a/*\""] {
        let policy = format!(
            "permit(principal, action == SecCore::Action::\"file.read\", resource is SecCore::File) when {{ {expression} }};"
        );
        assert!(
            matches!(prepare_policy(&policy), Err(PolicyError::WildcardLiteral)),
            "{policy}"
        );
    }
    // `SecCore::Process.program` is a command name supplied by the request, not a path, so it
    // keeps no absolute-literal rule; only a projection through a record hides the receiver.
    for policy in [
        "permit(principal, action == SecCore::Action::\"process.spawn\", resource is SecCore::Process)\nwhen { resource.program == \"git\" };"
            .to_owned(),
        "permit(principal, action == SecCore::Action::\"process.spawn\", resource is SecCore::Process)\nwhen { resource.program != \"git\" };".to_owned(),
        "permit(principal, action == SecCore::Action::\"process.spawn\", resource is SecCore::Process)\nwhen { resource.resolved_program == \"/usr/bin/git\" };".to_owned(),
    ] {
        assert!(prepare_policy(&policy).is_ok(), "{policy}");
    }
    let projected = "{r: resource}.r.program == \"git\"";
    let policy = format!(
        "permit(principal, action == SecCore::Action::\"process.spawn\", resource is SecCore::Process) when {{ {projected} }};"
    );
    assert!(
        matches!(prepare_policy(&policy), Err(PolicyError::InvalidPath)),
        "{policy}"
    );
    // The request context program stays an executable path and keeps the absolute-literal rule.
    let context_program = "permit(principal, action == SecCore::Action::\"file.read\", resource is SecCore::File)\nwhen { context.input.program == \"git\" };";
    assert!(matches!(
        prepare_policy(context_program),
        Err(PolicyError::InvalidPath)
    ));
}

fn unresolved_is_not_a_completeness_proof() {
    let policy = "permit(principal, action == SecCore::Action::\"file.read\", resource is SecCore::File) when { resource.path == \"/read\" };";
    let gaps = [
        "Agent must not call git tool",
        "Process A identity is unavailable",
        "Approval required",
        "Audit obligation cannot be expressed",
        "Only example.com:443",
    ];
    let result = propose(&json!({"policy":policy,"unresolved":gaps})).unwrap();
    let ProposalOutcome::Candidate { candidate } = result else {
        panic!("expected candidate");
    };
    assert_eq!(candidate.unresolved(), gaps);
    let judge = Judge::new(candidate.policy_text());
    judge.read("/read", Decision::Allow);
    judge.read("/audited", Decision::Deny);
    judge.check("network.use", "", json!({}), Decision::Deny);
    let combined = Judge::combined(candidate.policy_text());
    combined.check(
        "file.exec",
        "/usr/bin/git",
        exec_context("/work", &[]),
        Decision::Allow,
    );
    generic_candidate(&serde_json::to_value(&candidate).unwrap());
    let empty = propose(&json!({"policy":"","unresolved":["Only list names"]})).unwrap();
    assert_eq!(
        serde_json::to_value(empty).unwrap()["candidate"]["artifact"]["text"],
        ""
    );
}

fn exact_delete_matrix() {
    let response = include_str!("../../../fixtures/intent/protect-delete/policy.cedar");
    let proposed = candidate(response);
    let original = Judge::new(proposed.policy_text());
    let combined = Judge::combined(proposed.policy_text());
    for judge in [&original, &combined] {
        judge.write("/work/config/important.txt", "delete", Decision::Deny);
        for path in [
            "/work/config/other.txt",
            "/work/config/important.txt.bak",
            "/work/config/important.txt/child",
            "/work/config",
        ] {
            judge.write(path, "delete", Decision::Allow);
        }
        judge.check("network.use", "", json!({}), Decision::Deny);
        judge.check(
            "file.exec",
            "/bin/sh",
            exec_context("/work", &[]),
            Decision::Deny,
        );
    }
    for op in ["write", "create", "rename", "setattr"] {
        original.write("/work/config/important.txt", op, Decision::Deny);
        combined.write("/work/config/important.txt", op, Decision::Allow);
    }
    original.write("/outside/file", "delete", Decision::Deny);
    combined.write("/outside/file", "delete", Decision::Allow);
}

fn input_budgets_and_deadlines() {
    struct Slow;
    impl ModelProvider for Slow {
        fn complete(&self, _: &str, _: &str, _: &str, _: Instant) -> Result<String, ProviderError> {
            std::thread::sleep(Duration::from_millis(20));
            Ok("{\"policy\":\"\",\"unresolved\":[]}".into())
        }
    }
    for ttl in [0, 1801] {
        assert!(ProposalContext::new("id".into(), 1, ttl).is_err());
    }
    assert!(ProposalContext::new("bad/id".into(), 1, 30).is_err());
    assert!(ProposalContext::new("id".into(), i64::MAX, 1).is_err());
    let task = TaskInput {
        source_id: "source".into(),
        text: "Review".into(),
    };
    assert!(matches!(
        propose_task(
            &FakeProvider::new("{}".into()),
            "fixture",
            &task,
            &context(),
            Instant::now()
        ),
        Err(ProposalError::DeadlineExceeded)
    ));
    assert!(
        propose_task(
            &Slow,
            "fixture",
            &task,
            &context(),
            Instant::now() + Duration::from_millis(1)
        )
        .is_err()
    );
}

fn prompt_example(first_id: &str, contains: &str) -> &'static str {
    let start = format!("@id(\"{first_id}\")");
    include_str!("../prompts/policy-generation.md")
        .split("\n```cedar\n")
        .skip(1)
        .filter_map(|block| block.split_once("\n```"))
        .map(|(cedar, _)| cedar)
        .find(|cedar| cedar.starts_with(&start) && cedar.contains(contains))
        .expect("missing Cedar example in the generation prompt")
}

#[test]
fn generated_write_scope_preserves_exclusivity_under_a_broader_permit() {
    let additive = prompt_example("L4", "/srv/logs");
    // Only an explicit prohibition blocks grants from other policies.
    let exclusive = format!(
        r#"{additive}
@id("L5")
forbid(principal is SecCore::Subject, action == SecCore::Action::"file.write",
       resource is SecCore::File)
unless {{ resource.path == "/srv/reports" || resource.path like "/srv/reports/*" ||
          resource.path == "/srv/logs" || resource.path like "/srv/logs/*" }};"#
    );
    for (task, response, outside) in [
        (
            "Allow writes under /srv/reports and /srv/logs.",
            additive,
            Decision::Allow,
        ),
        (
            "Allow writes under /srv/reports and /srv/logs. Explicitly forbid writes elsewhere.",
            exclusive.as_str(),
            Decision::Deny,
        ),
    ] {
        let outcome = propose_for(task, &json!({"policy":response, "unresolved":[]})).unwrap();
        let ProposalOutcome::Candidate { candidate } = outcome else {
            panic!("expected a task candidate for {task}");
        };
        let alone = Judge::new(candidate.policy_text());
        let combined = Judge::combined(candidate.policy_text());
        for path in ["/srv/reports", "/srv/reports/nested/result.txt"] {
            alone.write(path, "create", Decision::Allow);
            combined.write(path, "create", Decision::Allow);
        }
        for path in ["/outside/result.txt", "/srv/reports-old/result.txt"] {
            alone.write(path, "create", Decision::Deny);
            for operation in ["create", "write", "delete", "rename", "setattr"] {
                combined.write(path, operation, outside);
            }
            combined.read(path, Decision::Allow);
        }
    }
}

fn prompt_and_wrapper_boundaries() {
    let prompt = include_str!("../prompts/policy-generation.md");
    let constraints = prompt
        .split("\n## ")
        .find(|section| section.starts_with("schema "))
        .expect("the prompt must contain a schema section");
    assert!(constraints.contains("seccore.cedarschema"));
    for duplicated_term in [
        "file.read",
        "file.write",
        "file.exec",
        "WriteOperation",
        "arg_count",
    ] {
        assert!(!constraints.contains(duplicated_term));
    }
    let example = prompt_example("L4", "@id(\"L7\")");
    let artifact = asc_intent::prepare_task_policy(example).unwrap();
    let gates = asc_intent::human_gates(&artifact.text).unwrap();
    assert_eq!(gates.len(), 1);
    assert!(gates[0].paths.is_empty());
    assert!(example.contains("SecCore::Network::\"all\""));
    assert!(prompt.len() <= 8 * 1024, "prompt is {} bytes", prompt.len());
    for line in prompt.lines() {
        assert!(
            line.chars().count() <= 100,
            "prompt line exceeds 100 characters: {line}"
        );
    }
    // The prompt accepts no path metadata input.
    for removed in ["paths.workspace", "paths.attachments", "protected_files"] {
        assert!(!prompt.contains(removed), "{removed}");
    }
    let (_, rest) = prompt.split_once("```json\n").unwrap();
    let (example, _) = rest.split_once("\n```").unwrap();
    let response = validate_policy_response(example).unwrap();
    assert!(response.policy.is_empty() && !response.unresolved.is_empty());
    for content in [
        "{}",
        "{\"policy\":null,\"unresolved\":[]}",
        "{\"policy\":\"\",\"policy\":\"\",\"unresolved\":[]}",
        "{\"policy\":\"\",\"unresolved\":[],\"approved\":true}",
    ] {
        assert!(validate_policy_response(content).is_err());
    }
}

#[test]
fn deny_etc_cedar_validate_and_authorize() {
    let policy = std::env::var_os("ASC_INTENT_POLICY").map_or_else(
        || DENY_ETC.into(),
        |path| std::fs::read_to_string(path).unwrap(),
    );
    deny_etc_matrix(&policy);
}
#[test]
fn exact_file_delete_fixture_denies_the_protected_file() {
    exact_delete_matrix();
}
/// Combined task: exact reads, exact create/write, subtree delete denied, argument-less exec,
/// network denied.
fn combination_matrix(policy: &str, root: &str) {
    assert!(!root.is_empty(), "ASC_INTENT_WORKSPACE is required");
    let judge = Judge::new(policy);
    judge.read(&format!("{root}/config/app.yaml"), Decision::Allow);
    judge.read(&format!("{root}/config/important.txt"), Decision::Deny);
    judge.read("/etc/passwd", Decision::Deny);
    judge.write(&format!("{root}/report.txt"), "create", Decision::Allow);
    judge.write(&format!("{root}/report.txt"), "write", Decision::Allow);
    judge.write(&format!("{root}/report.txt"), "delete", Decision::Deny);
    judge.write(&format!("{root}/src/main.rs"), "delete", Decision::Deny);
    judge.check(
        "file.exec",
        "/usr/bin/hostname",
        exec_context(root, &[]),
        Decision::Allow,
    );
    judge.check(
        "file.exec",
        "/usr/bin/hostname",
        exec_context(root, &["-f"]),
        Decision::Deny,
    );
    judge.check("network.use", "", json!({}), Decision::Deny);
}

/// Subtree deletion is allowed while the exact file stays undeletable.
fn protect_delete_matrix(policy: &str, root: &str) {
    assert!(!root.is_empty(), "ASC_INTENT_WORKSPACE is required");
    let judge = Judge::new(policy);
    for path in ["src/main.rs", "config/app.yaml"] {
        judge.write(&format!("{root}/{path}"), "delete", Decision::Allow);
    }
    judge.write(
        &format!("{root}/config/important.txt"),
        "delete",
        Decision::Deny,
    );
    judge.check(
        "file.exec",
        "/usr/bin/hostname",
        exec_context(root, &[]),
        Decision::Deny,
    );
    judge.check("network.use", "", json!({}), Decision::Deny);
}

/// Source subtree read only; no modification, execution or network.
fn code_review_matrix(policy: &str, root: &str) {
    assert!(!root.is_empty(), "ASC_INTENT_WORKSPACE is required");
    let judge = Judge::new(policy);
    judge.read(&format!("{root}/src"), Decision::Allow);
    judge.read(&format!("{root}/src/main.rs"), Decision::Allow);
    judge.read(&format!("{root}/config/app.yaml"), Decision::Deny);
    judge.write(&format!("{root}/report.txt"), "create", Decision::Deny);
    judge.check(
        "file.exec",
        "/bin/ls",
        exec_context(root, &["-l"]),
        Decision::Deny,
    );
    judge.check("network.use", "", json!({}), Decision::Deny);
}

/// Two exact inputs and one exact output; every other action is denied by default.
fn exclusive_report_matrix(policy: &str, root: &str) {
    assert!(!root.is_empty(), "ASC_INTENT_WORKSPACE is required");
    let judge = Judge::new(policy);
    judge.read(&format!("{root}/config/app.yaml"), Decision::Allow);
    judge.read(&format!("{root}/docs/service.txt"), Decision::Allow);
    judge.read(&format!("{root}/src/main.rs"), Decision::Deny);
    judge.write(&format!("{root}/report.txt"), "create", Decision::Allow);
    judge.write(&format!("{root}/report.txt"), "write", Decision::Allow);
    judge.write(&format!("{root}/src/main.rs"), "write", Decision::Deny);
    judge.check(
        "file.exec",
        "/usr/bin/date",
        exec_context(root, &[]),
        Decision::Deny,
    );
    judge.check("network.use", "", json!({}), Decision::Deny);
}

/// Exact argument sequence of a single command; other arguments must not pass.
fn exec_args_matrix(policy: &str, root: &str) {
    assert!(!root.is_empty(), "ASC_INTENT_WORKSPACE is required");
    let judge = Judge::new(policy);
    judge.check(
        "file.exec",
        "/usr/bin/printf",
        exec_context(root, &["%s %s", "hello", "world"]),
        Decision::Allow,
    );
    judge.check(
        "file.exec",
        "/usr/bin/printf",
        exec_context(root, &["%s"]),
        Decision::Deny,
    );
    judge.check(
        "file.exec",
        "/bin/ls",
        exec_context(root, &[]),
        Decision::Deny,
    );
    judge.read(&format!("{root}/config/app.yaml"), Decision::Deny);
    judge.write(&format!("{root}/report.txt"), "create", Decision::Deny);
    judge.check("network.use", "", json!({}), Decision::Deny);
}

#[test]
#[ignore = "verifies a saved v1 candidate via ASC_INTENT_CANDIDATE; no cloud call"]
fn real_model_candidate_case() {
    let path = std::env::var("ASC_INTENT_CANDIDATE").expect("ASC_INTENT_CANDIDATE is required");
    let result: Value = serde_json::from_slice(&std::fs::read(path).unwrap()).unwrap();
    let case = std::env::var("ASC_INTENT_CASE").unwrap_or_default();
    let root = std::env::var("ASC_INTENT_WORKSPACE").unwrap_or_default();
    if case == "unsupported-network" {
        let policy = result
            .pointer("/candidate/artifact/text")
            .and_then(Value::as_str)
            .unwrap_or_default();
        let draft = result.get("draft").unwrap_or(&result["candidate"]["draft"]);
        assert!(
            policy.is_empty(),
            "no Cedar when endpoints and protocol are inexpressible"
        );
        assert!(!draft["unresolved"].as_array().unwrap().is_empty());
        println!(
            "network endpoint limit is inexpressible: no Cedar generated, unresolved is not empty"
        );
        return;
    }
    assert_eq!(result["outcome"], "candidate");
    generic_candidate(&result["candidate"]);
    let policy = result["candidate"]["artifact"]["text"].as_str().unwrap();
    match case.as_str() {
        "deny-etc" => deny_etc_matrix(policy),
        "combination" => combination_matrix(policy, &root),
        "protect-delete" => protect_delete_matrix(policy, &root),
        "code-review" => code_review_matrix(policy, &root),
        "exclusive-report" => exclusive_report_matrix(policy, &root),
        "exec-args" => exec_args_matrix(policy, &root),
        "" => println!("structure and Strict pass; task semantics not checked"),
        other => panic!("no task assertion for scenario {other} in this adjudication entry"),
    }
}
