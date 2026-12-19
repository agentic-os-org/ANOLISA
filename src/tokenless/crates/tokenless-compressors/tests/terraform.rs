//! End-of-output handling for Terraform diagnostics captured by a shell.

use tokenless_ccr::RecoveryMethod;
use tokenless_compressors::{BuildLogCompressor, BuildLogMode, BuildLogOutcome, Recoverability};

const REFERENCE: &str = "[same detail as Terraform diagnostic #1]";
const DETAIL: &str = "An input variable with the name \"subnet_cidr\" has not been declared. This\nvariable can be declared with a variable \"subnet_cidr\" {} block.";

fn source(line: u8) -> String {
    format!(
        "\nError: Reference to undeclared input variable\n\n  on network.tf line {line}, in output \"subnet_{line}\":\n{line:>4}: output \"subnet_{line}\" {{ value = var.subnet_cidr }}\n\n"
    )
}

fn compress(text: &str) -> BuildLogOutcome {
    BuildLogCompressor.compress_with_options(
        text,
        None,
        &RecoveryMethod::None,
        BuildLogMode::DiagnosticFailure,
    )
}

#[test]
fn keeps_the_terminator_of_each_repeated_paragraph() {
    for newline in ["\n", "\r\n"] {
        let prefix = format!("{}{DETAIL}\n{}", source(1), source(2)).replace('\n', newline);
        let detail = DETAIL.replace('\n', newline);
        // Command substitution drops the final newline. A host may also
        // supply a different terminator without changing the paragraph.
        for ending in ["", "\n", "\r\n"] {
            let input = format!("{prefix}{detail}{ending}");
            let result = compress(&input);
            assert_eq!(result.recoverability, Recoverability::Lossless);
            assert!(result.stash_writes.is_empty());
            assert_eq!(result.output, format!("{prefix}{REFERENCE}{ending}"));
            assert_eq!(result.output.replace(REFERENCE, &detail), input);
            assert_eq!(compress(&result.output).output, result.output);
        }
    }
}

#[test]
fn preserves_differences_inside_the_paragraph() {
    let prefix = format!("{}{DETAIL}\n{}", source(1), source(2));
    for detail in [
        DETAIL.replace('\n', "\r\n"),
        format!("{DETAIL} "),
        format!("{DETAIL}\r"),
        DETAIL.trim_end_matches('.').to_owned(),
    ] {
        let input = format!("{prefix}{detail}");
        assert_eq!(compress(&input).output, input);
    }
}

#[test]
fn extra_carriage_return_is_control_data() {
    let input = format!("{}{DETAIL}\r\r\n{}{DETAIL}\r\r\n", source(1), source(2));
    assert_eq!(compress(&input).output, input);
}
