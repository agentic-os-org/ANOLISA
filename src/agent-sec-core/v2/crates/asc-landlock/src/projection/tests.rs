use super::{Scope, compile, content_access, entry_access, read_access};
use asc_policy_types::cedar::CedarPolicySource;
use landlock::AccessFs;
use std::path::Path;

#[test]
fn projected_grants_preserve_explicit_rights_and_skip_unrelated_statements() {
    let tmp = tempfile::tempdir().unwrap();
    let root = tmp.path().to_str().unwrap();
    let source = CedarPolicySource {
        schema: asc_policy_cedar::schema::embedded_reference(),
        text: format!(
            r#"
permit(principal, action in [SecCore::Action::"file.read", SecCore::Action::"file.write"],
    resource is SecCore::File)
when {{ resource.path == "{root}/out" || resource.path like "{root}/out/*" ||
        resource.path == "{root}/previous.zip" }};
@id("network")
permit(principal, action == SecCore::Action::"network.use", resource == SecCore::Network::"all");
@id("exec")
permit(principal, action == SecCore::Action::"file.exec", resource is SecCore::File);
"#,
        ),
    };
    let plan = compile(&source, Path::new("/usr/bin/bash"), 1000).unwrap();
    let scope = |leaf: &str, tree: bool| Scope::new(&format!("{root}/{leaf}"), tree).unwrap();
    let rights = |leaf: &str, tree: bool| plan.access[&scope(leaf, tree)];
    assert_eq!(
        rights("out", true),
        read_access() | content_access() | entry_access()
    );
    assert_eq!(
        rights("previous.zip", false),
        content_access() | AccessFs::ReadFile
    );
    assert!(!plan.access.contains_key(&scope("credentials", true)));
    assert!(
        plan.diagnostics
            .iter()
            .any(|message| message.contains("Cedar statement network: skipped non-file"))
    );
    assert!(
        plan.diagnostics
            .iter()
            .any(|message| message.contains("Cedar statement exec: skipped grant"))
    );
}

#[test]
fn restrictions_without_remaining_grants_deny_the_entire_access_group() {
    let source = CedarPolicySource {
        schema: asc_policy_cedar::schema::embedded_reference(),
        text: r#"
permit(principal, action == SecCore::Action::"file.read", resource is SecCore::File)
when { resource.path == "/private" };
forbid(principal, action == SecCore::Action::"file.read", resource is SecCore::File)
when { resource.path == "/private" };
@advice("{\"verdict\":\"escalate\",\"message\":\"Confirm file writes\"}")
permit(principal, action == SecCore::Action::"file.write", resource is SecCore::File)
when { context.input.operation == SecCore::WriteOperation::"write" &&
       resource.path == "/private" };
forbid(principal, action == SecCore::Action::"file.write", resource is SecCore::File)
when { resource.path == "/private" &&
       context.input.operation == SecCore::WriteOperation::"delete" };
"#
        .into(),
    };
    let plan = compile(&source, Path::new("/usr/bin/bash"), 1000).unwrap();
    assert!(plan.access.is_empty());
    assert!(plan.diagnostics.iter().any(|message| {
        message.contains("file access denied because runtime advice is unavailable")
    }));
}
