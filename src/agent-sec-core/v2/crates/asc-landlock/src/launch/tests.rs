use super::{cedar_source, prepare_file_projection};
use std::{fs, path::Path};

#[test]
fn prepares_projected_ruleset_without_restricting_caller() {
    if std::env::var_os("ASC_TASK_LANDLOCK_INTEGRATION").is_none() {
        return;
    }
    let tmp = tempfile::tempdir().unwrap();
    let file = tmp.path().join("report.txt");
    fs::write(&file, "").unwrap();
    let source = cedar_source(format!(
        r#"permit(principal,
                action in [SecCore::Action::"file.read", SecCore::Action::"file.write"],
                resource is SecCore::File)
            when {{
                resource.path == "/dev/null" ||
                resource.path == "{}" ||
                (resource.path == "/usr" || resource.path like "/usr/*")
            }};"#,
        file.display(),
    ))
    .unwrap();

    let (_rules, diagnostics) =
        prepare_file_projection(&source, Path::new("/bin/sh"), false).unwrap();
    assert!(diagnostics.is_empty());
}
