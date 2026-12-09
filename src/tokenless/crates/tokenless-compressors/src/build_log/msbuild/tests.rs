use tokenless_ccr::RecoveryMethod;

use crate::{BuildLogCompressor, BuildLogMode, BuildLogOperation, Recoverability};

fn diagnostic_at(line: usize, level: &str) -> String {
    format!(
        "Diagnostics.cs({line},5): {level} CS0618: Use the current supported indexing call. \
         [E:\\Example workspace\\MSBuild project\\Example.csproj]\r\n"
    )
}

fn compress(input: &str) -> crate::BuildLogOutcome {
    assert!(BuildLogCompressor::detect(input));
    BuildLogCompressor.compress_with_options(
        input,
        None,
        &RecoveryMethod::None,
        BuildLogMode::DiagnosticFailure,
    )
}

#[test]
fn reconstructs_identical_minimal_logger_runs_with_crlf() {
    let diagnostics: Vec<_> = (1..=4).map(|line| diagnostic_at(line, "warning")).collect();
    let run = diagnostics.concat();
    let input = format!("{run}\r\n{run}");
    let result = compress(&input);
    assert_eq!(result.recoverability, Recoverability::Lossless);
    assert_eq!(result.operations, [BuildLogOperation::Reduction]);
    assert!(result.stash_writes.is_empty());
    let marker = "[MSBuild repeats diagnostic lines 1,2,3,4 with 0 leading spaces.]\r\n";
    assert_eq!(result.output, format!("{run}\r\n{marker}"));
    assert_eq!(result.output.replacen(marker, &run, 1), input);
}

#[test]
fn reconstructs_summary_groups_in_order_with_their_indentation() {
    let first = diagnostic_at(10, "warning");
    let second = diagnostic_at(20, "error").replace("CS0618", "CS0103");
    let third = diagnostic_at(30, "warning");
    let warnings = format!("  {first}  {third}");
    let errors = format!("  {second}");
    let build = format!(
        "{first}{second}{third}\r\n生成失败。\r\n\r\n         Build target ->\r\n{warnings}\r\nLink target ->\r\n{errors}\r\n         \x20   2 个警告\r\n    1 个错误\r\n\r\n已用时间 00:00:00.62\r\n"
    );
    let result = compress(&build);
    assert_eq!(result.recoverability, Recoverability::Lossless);
    assert_eq!(result.operations, [BuildLogOperation::Reduction]);
    assert!(result.stash_writes.is_empty());
    let warn_marker = "[MSBuild repeats diagnostic lines 1,3 with 2 leading spaces.]\r\n";
    let err_marker = "[MSBuild repeats diagnostic lines 2 with 2 leading spaces.]\r\n";
    assert!(result.output.contains(warn_marker));
    assert!(result.output.contains(err_marker));
    assert_eq!(
        result
            .output
            .replacen(warn_marker, &warnings, 1)
            .replacen(err_marker, &errors, 1),
        build
    );
    assert_eq!(compress(&result.output).output, result.output);
}

#[test]
fn leaves_unique_diagnostics_and_incomplete_summaries_intact() {
    let warning = diagnostic_at(5, "warning").replace("\r\n", "\n");
    let different = diagnostic_at(15, "warning").replace("\r\n", "\n");
    let header = format!("{warning}\nBuild succeeded.\n\n");
    let footer = "    1 Warning(s)\n    0 Error(s)\n\nTime Elapsed 00:00:00.66\n";
    let intact = format!("{header}{warning}\n{footer}");
    assert_eq!(compress(&intact).operations, [BuildLogOperation::Reduction]);
    for input in [
        format!("{header}{different}\n{footer}"),
        format!("{header}{warning}\n    1 Warning(s)\n"),
        intact.replace("1 Warning(s)", "2 Warning(s)"),
        format!("{warning}\n{different}"),
    ] {
        let result = compress(&input);
        assert_eq!(result.output, input);
        assert!(result.operations.is_empty());
    }
}

#[test]
fn leaves_markdown_examples_verbatim() {
    let warning = diagnostic_at(5, "warning");
    let input = format!(
        "{warning}Build succeeded.\r\n\r\n```text\r\n{warning}```\r\n\r\n\
         1 Warning(s)\r\n0 Error(s)\r\n\r\nTime Elapsed 00:00:00.66\r\n"
    );
    let result = compress(&input);
    assert_eq!(result.output, input);
    assert!(result.operations.is_empty());
}
