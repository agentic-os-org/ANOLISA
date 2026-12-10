use tokenless_ccr::RecoveryMethod;

use crate::Recoverability;
use crate::build_log::{BuildLogCompressor, BuildLogMode, BuildLogOperation};
use crate::terminal_cleanup::clean_terminal;

const DETAIL: &str = "An input variable with the name \"subnet_cidr\" has not been declared. This\nvariable can be declared with a variable \"subnet_cidr\" {} block.";
const TITLE: &str = "Error: Reference to undeclared input variable";

fn record(title: &str, line: usize, detail: &str) -> String {
    format!(
        "\n{title}\n\n  on network.tf line {line}, in output \"subnet{line}\":\n   {line}: output \"subnet{line}\" {{ value = var.subnet_cidr }}\n\n{detail}\n"
    )
}

fn boxed(record: &str) -> String {
    let lines = record.trim_matches('\n').lines().collect::<Vec<_>>();
    format!(
        "\x1b[31m╷\x1b[0m\n│ {}\n\x1b[31m╵\x1b[0m\n",
        lines.join("\n│ ")
    )
}

fn compress(input: &str) -> super::super::BuildLogOutcome {
    BuildLogCompressor.compress_with_options(
        input,
        None,
        &RecoveryMethod::None,
        BuildLogMode::DiagnosticFailure,
    )
}

#[test]
fn shares_detail_in_order_and_preserves_original_diagnostics() {
    let other = record("Warning: A different diagnostic", 2, DETAIL);
    let input = record(TITLE, 1, DETAIL) + &other + &record(TITLE, 3, DETAIL);
    assert!(BuildLogCompressor::detect(&input));
    let outcome = compress(&input);
    assert_eq!(outcome.recoverability, Recoverability::Lossless);
    assert!(outcome.stash_writes.is_empty());
    assert_eq!(outcome.operations, [BuildLogOperation::Reduction]);
    assert_eq!(
        outcome.output,
        record(TITLE, 1, DETAIL)
            + &other
            + &record(TITLE, 3, "[same detail as Terraform diagnostic #1]")
    );
    assert_eq!(compress(&outcome.output).output, outcome.output);
}

#[test]
fn shares_details_in_colorized_boxes_without_losing_locations() {
    let first = boxed(&record(TITLE, 1, DETAIL));
    let second = boxed(&record(TITLE, 2, DETAIL));
    let input = first + &second;
    assert!(BuildLogCompressor::detect(&input));
    let outcome = compress(&input);
    assert_eq!(
        outcome.operations,
        [
            BuildLogOperation::TerminalCleanup,
            BuildLogOperation::Reduction
        ]
    );
    assert_eq!(
        outcome.output.replace(
            "[same detail as Terraform diagnostic #1]",
            &DETAIL.replace('\n', "\n│ ")
        ),
        clean_terminal(&input),
    );
}

#[test]
fn retains_distinct_or_incomplete_diagnostics() {
    let first = record(TITLE, 1, DETAIL);
    let different = first.clone() + &record(TITLE, 2, &format!("{DETAIL} Check the module input."));
    assert_eq!(compress(&different).output, different);

    let mixed = format!(
        "provider initialization log\n{first}{}",
        record(TITLE, 2, DETAIL)
    );
    assert!(!BuildLogCompressor::detect(&mixed));
    assert_eq!(compress(&mixed).output, mixed);

    let complete = boxed(&first);
    let partial = boxed(&record(TITLE, 2, DETAIL));
    let incomplete = complete + partial.split('╵').next().expect("box has a body");
    assert!(!BuildLogCompressor::detect(&incomplete));
}

#[test]
fn preserves_crlf_between_diagnostics() {
    let input = (record(TITLE, 1, DETAIL) + &record(TITLE, 2, DETAIL)).replace('\n', "\r\n");
    let outcome = compress(&input);
    assert_eq!(outcome.operations, [BuildLogOperation::Reduction]);
    assert_eq!(
        outcome.output.replace(
            "[same detail as Terraform diagnostic #1]",
            &DETAIL.replace('\n', "\r\n")
        ),
        input,
    );
}
