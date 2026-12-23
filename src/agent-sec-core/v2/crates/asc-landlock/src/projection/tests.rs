use super::{Scope, compile, content_access, entry_access, read_access, remove_access};
use asc_policy_types::cedar::CedarPolicySource;
use landlock::AccessFs;
use std::path::Path;

use crate::DiagnosticKind;
use crate::launch::file_access_for_abi;

#[test]
fn cgroup_file_rules_neither_grant_nor_restrict_launch_access() {
    for effect in ["permit", "forbid"] {
        let source = CedarPolicySource {
            schema: asc_policy_cedar::schema::embedded_reference(),
            text: format!(
                r#"{effect}(principal is SecCore::Cgroup,
                    action == SecCore::Action::"file.read", resource is SecCore::File)
                    when {{ principal has cgroupId && principal.cgroupId == "123"
                            && resource.path == "/secret" }};"#
            ),
        };
        let plan = compile(
            &source,
            Path::new("/usr/bin/true"),
            1000,
            file_access_for_abi(3),
        )
        .unwrap();
        assert!(plan.access.is_empty());
        assert!(!plan.has_applicable_rules);
        assert_eq!(plan.diagnostics.len(), 1);
        assert_eq!(plan.diagnostics[0].kind, DiagnosticKind::NotApplicable);
        assert!(plan.diagnostics[0].to_string().contains("cgroup"));
    }
}

#[test]
fn default_policy_projects_execution_only_on_system_trees() {
    let source = asc_policy_cedar::default_policy::default_policy_source();
    let plan = compile(
        &source,
        Path::new("/usr/bin/true"),
        1000,
        file_access_for_abi(3),
    )
    .unwrap();
    assert!(plan.handles_execution);
    let executable: Vec<_> = plan
        .access
        .iter()
        .filter(|(_, rights)| rights.contains(AccessFs::Execute))
        .map(|(scope, _)| (scope.path.as_str(), scope.tree))
        .collect();
    assert_eq!(
        executable,
        [
            ("/bin", true),
            ("/lib", true),
            ("/lib64", true),
            ("/usr", true)
        ]
    );
}

#[test]
fn projects_only_the_requested_filesystem_permissions_available_in_each_abi() {
    let source = CedarPolicySource {
        schema: asc_policy_cedar::schema::embedded_reference(),
        text: r#"
permit(principal, action == SecCore::Action::"file.write", resource is SecCore::File)
when { (resource.path == "/out" || resource.path like "/out/*") ||
       resource.path == "/report" || resource.path == "/dev/null" };
"#
        .into(),
    };
    let out = Scope::new("/out", true).unwrap();
    let report = Scope::new("/report", false).unwrap();
    let null = Scope::new("/dev/null", false).unwrap();
    for abi in 1..=5 {
        let selected = file_access_for_abi(abi);
        let plan = compile(&source, Path::new("/usr/bin/bash"), 1000, selected).unwrap();
        assert!(!plan.handles_execution);
        assert!(!plan.access[&out].contains(AccessFs::Execute));
        assert_eq!(plan.access[&out].contains(AccessFs::Refer), abi >= 2);
        assert_eq!(plan.access[&out].contains(AccessFs::Truncate), abi >= 3);
        assert_eq!(plan.access[&out].contains(AccessFs::IoctlDev), abi >= 5);
        assert!(!plan.access[&report].contains(AccessFs::IoctlDev));
        assert_eq!(plan.access[&null].contains(AccessFs::IoctlDev), abi >= 5);
        assert!(!plan.access[&null].contains(AccessFs::Truncate));
        assert!(
            plan.access
                .values()
                .all(|access| selected.contains(*access))
        );
    }
}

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
        resource.path like "{root}/extra/*" || resource.path == "{root}/extra" ||
        resource.path == "{root}/previous.zip" }};
@id("network")
permit(principal, action == SecCore::Action::"network.use", resource == SecCore::Network::"all");
@id("exec")
permit(principal, action == SecCore::Action::"file.exec", resource is SecCore::File);
"#,
        ),
    };
    let plan = compile(
        &source,
        Path::new("/usr/bin/bash"),
        1000,
        file_access_for_abi(3),
    )
    .unwrap();
    let scope = |leaf: &str, tree: bool| Scope::new(&format!("{root}/{leaf}"), tree).unwrap();
    let rights = |leaf: &str, tree: bool| plan.access[&scope(leaf, tree)];
    assert_eq!(
        rights("out", true),
        read_access() | content_access() | entry_access()
    );
    assert_eq!(rights("extra", true), rights("out", true));
    assert_eq!(
        rights("previous.zip", false),
        content_access() | AccessFs::ReadFile
    );
    assert!(!plan.access.contains_key(&scope("credentials", true)));
    assert!(
        plan.diagnostics
            .iter()
            .all(|diagnostic| diagnostic.kind != DiagnosticKind::Unenforced)
    );
    assert!(plan.diagnostics.iter().any(|message| {
        message
            .to_string()
            .contains("Cedar statement network: skipped non-file")
    }));
    assert!(plan.handles_execution);
    assert_eq!(
        plan.access[&Scope::new("/", true).unwrap()],
        AccessFs::Execute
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
    let plan = compile(
        &source,
        Path::new("/usr/bin/bash"),
        1000,
        file_access_for_abi(3),
    )
    .unwrap();
    assert!(plan.access.is_empty());
    assert!(
        plan.diagnostics
            .iter()
            .any(|diagnostic| diagnostic.kind == DiagnosticKind::Mapped)
    );
    assert!(
        plan.diagnostics
            .iter()
            .all(|diagnostic| diagnostic.kind != DiagnosticKind::Unenforced)
    );
    assert!(plan.diagnostics.iter().any(|message| {
        message
            .to_string()
            .contains("runtime advice unavailable; withholding matching grants")
    }));
}

#[test]
fn projects_mixed_policy_without_hiding_restrictions_it_cannot_enforce() {
    let source = CedarPolicySource {
        schema: asc_policy_cedar::schema::embedded_reference(),
        text: r#"
@id("2")
permit(principal, action == SecCore::Action::"file.read", resource is SecCore::File)
when { resource.path == "/" || resource.path like "/*" };
@id("3")
permit(principal, action == SecCore::Action::"file.write", resource is SecCore::File)
when { resource.path == "/releases" || resource.path like "/releases/*" ||
       resource.path == "/out" || resource.path like "/out/*" ||
       resource.path == "/config" || resource.path like "/config/*" ||
       resource.path == "/dist" || resource.path like "/dist/*" };
@id("4")
forbid(principal, action == SecCore::Action::"file.write", resource is SecCore::File)
when { (resource.path == "/releases/rollback" || resource.path like "/releases/rollback/*") &&
       context.input.operation == SecCore::WriteOperation::"write" };
@id("6")
forbid(principal, action == SecCore::Action::"file.write", resource is SecCore::File)
when { resource.path == "/releases/previous.zip" &&
       context.input.operation == SecCore::WriteOperation::"delete" };
@id("9")
@message("Project credentials are protected")
forbid(principal, action == SecCore::Action::"file.read", resource is SecCore::File)
when { resource.path == "/project/credentials" || resource.path like "/project/credentials/*" };
@id("12")
@advice("{\"verdict\":\"escalate\",\"message\":\"Confirm config writes\"}")
permit(principal, action == SecCore::Action::"file.write", resource is SecCore::File)
when { resource.path == "/config" || resource.path like "/config/*" };
@id("13")
@advice("{\"verdict\":\"escalate\",\"message\":\"Confirm dist writes\"}")
permit(principal, action == SecCore::Action::"file.write", resource is SecCore::File)
when { resource.path == "/dist" || resource.path like "/dist/*" };
@id("pattern")
forbid(principal, action == SecCore::Action::"file.read", resource is SecCore::File)
when { resource.path == "/" || resource.path like "//*" };
"#
        .into(),
    };
    let plan = compile(
        &source,
        Path::new("/usr/bin/bash"),
        1000,
        file_access_for_abi(3),
    )
    .unwrap();
    let tree = |path| Scope::new(path, true).unwrap();
    assert_eq!(
        plan.access,
        [
            (tree("/"), read_access()),
            (tree("/out"), content_access() | entry_access()),
            (tree("/releases"), entry_access() & !remove_access()),
        ]
        .into()
    );
    for diagnostic in [
        "Cedar statement 4: withheld write content grant at /releases",
        "Cedar statement 6: withheld remove grant at /releases",
        "Cedar statement 12: runtime advice unavailable",
        "Cedar statement 13: runtime advice unavailable",
    ] {
        assert!(
            plan.diagnostics
                .iter()
                .any(|message| message.kind == DiagnosticKind::Narrowed
                    && message.to_string().starts_with(diagnostic)),
            "{diagnostic}: {:?}",
            plan.diagnostics
        );
    }
    for restriction in [
        "Cedar statement 9: read restriction at /project/credentials not enforced; retained grant at /",
        "Cedar statement 12: skipped setattr restriction",
        "Cedar statement 13: skipped setattr restriction",
        "Cedar statement pattern: skipped restriction",
    ] {
        assert!(
            plan.diagnostics
                .iter()
                .any(|message| message.kind == DiagnosticKind::Unenforced
                    && message.to_string().starts_with(restriction)),
            "{restriction}: {:?}",
            plan.diagnostics
        );
    }
}

#[test]
fn execution_alias_restriction_withholds_every_execution_grant() {
    let source = CedarPolicySource {
        schema: asc_policy_cedar::schema::embedded_reference(),
        text: r#"
@id("read")
permit(principal, action == SecCore::Action::"file.read", resource is SecCore::File)
when { resource.path == "/" || resource.path like "/*" };
@id("grant")
permit(principal, action == SecCore::Action::"file.exec", resource is SecCore::File)
when { resource.path == "/work/tool" || resource.path like "/work/tool/*" };
@id("alias")
@message("alias blocked")
forbid(principal, action == SecCore::Action::"file.exec", resource is SecCore::File)
when { resource.path == "/work/alias" };
"#
        .into(),
    };
    let plan = compile(
        &source,
        Path::new("/usr/bin/bash"),
        1000,
        file_access_for_abi(3),
    )
    .unwrap();
    assert!(plan.handles_execution);
    assert!(
        plan.access
            .values()
            .all(|rights| !rights.contains(AccessFs::Execute))
    );
    assert!(
        plan.access
            .get(&Scope::new("/", true).unwrap())
            .is_some_and(|rights| rights.contains(AccessFs::ReadFile))
    );
    assert!(
        plan.diagnostics.iter().any(|diagnostic| {
            diagnostic.kind == DiagnosticKind::Unenforced
                && diagnostic.statement_id == "alias"
                && diagnostic
                    .reason
                    .contains("withholding all execution grants")
        }),
        "{:?}",
        plan.diagnostics
    );
}

#[test]
fn read_alias_restriction_still_retains_grants() {
    let source = CedarPolicySource {
        schema: asc_policy_cedar::schema::embedded_reference(),
        text: r#"
@id("public")
permit(principal, action == SecCore::Action::"file.read", resource is SecCore::File)
when { resource.path == "/work/public" || resource.path like "/work/public/*" };
@id("system")
permit(principal, action == SecCore::Action::"file.read", resource is SecCore::File)
when { resource.path == "/usr" || resource.path like "/usr/*" };
@id("private")
forbid(principal, action == SecCore::Action::"file.read", resource is SecCore::File)
when { resource.path == "/work/private" ||
       resource.path like "/work/private/*" };
"#
        .into(),
    };
    let plan = compile(
        &source,
        Path::new("/usr/bin/bash"),
        1000,
        file_access_for_abi(3),
    )
    .unwrap();
    assert!(
        plan.access
            .get(&Scope::new("/usr", true).unwrap())
            .is_some_and(|rights| rights.contains(AccessFs::ReadFile))
    );
    assert!(
        plan.access
            .get(&Scope::new("/work/public", true).unwrap())
            .is_some_and(|rights| rights.contains(AccessFs::ReadFile))
    );
    assert!(
        plan.diagnostics.iter().any(|diagnostic| {
            diagnostic.kind == DiagnosticKind::Unenforced
                && diagnostic.statement_id == "private"
                && diagnostic
                    .reason
                    .contains("access through filesystem aliases is not ruled out")
        }),
        "{:?}",
        plan.diagnostics
    );
    assert!(plan.diagnostics.iter().all(|diagnostic| {
        !diagnostic
            .reason
            .contains("withholding all execution grants")
    }));
}
