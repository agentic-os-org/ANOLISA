use tokenless_ccr::RecoveryMethod;

use crate::Recoverability;
use crate::build_log::{BuildLogCompressor, BuildLogMode, BuildLogOperation};
use crate::terminal_cleanup::clean_terminal;

const DETAIL: &str = "An input variable with the name \"subnet_cidr\" has not been declared. This\nvariable can be declared with a variable \"subnet_cidr\" {} block.";
const TITLE: &str = "Error: Reference to undeclared input variable";
const FIRST_DETAIL: &str = "[detail from this file:1]";
const ORDINAL: &str = "[same detail as Terraform diagnostic #1]";

fn record(title: &str, line: usize, detail: &str) -> String {
    format!(
        "\n{title}\n\n  on network.tf line {line}, in output \"subnet{line}\":\n{line:>4}: output \"subnet{line}\" {{ value = var.subnet_cidr }}\n\n{detail}\n"
    )
}

fn boxed(record: &str) -> String {
    let mut boxed = String::from("\x1b[31m╷\x1b[0m\n");
    for line in record.trim_matches('\n').lines() {
        boxed.push('│');
        if !line.is_empty() {
            boxed.push(' ');
            boxed.push_str(line);
        }
        boxed.push('\n');
    }
    boxed.push_str("\x1b[31m╵\x1b[0m\n");
    boxed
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
        record(TITLE, 1, DETAIL) + &other + &record(TITLE, 3, FIRST_DETAIL)
    );
    assert_eq!(compress(&outcome.output).output, outcome.output);
}

#[test]
fn shares_details_in_colorized_boxes_without_losing_locations() {
    let first = boxed(&record(TITLE, 1, DETAIL));
    let second = boxed(&record(TITLE, 2, DETAIL)).replace("\x1b[31m", "\x1b[38:2::255:0:0m");
    let input = first + &second;
    assert!(BuildLogCompressor::detect(&input));
    let private = input.replacen("\x1b[31m", "\x1b[>4;2m", 1);
    assert!(!BuildLogCompressor::detect(&private));
    let outcome = compress(&input);
    assert_eq!(
        outcome.operations,
        [
            BuildLogOperation::TerminalCleanup,
            BuildLogOperation::Reduction
        ]
    );
    assert_eq!(
        outcome
            .output
            .replace(FIRST_DETAIL, &DETAIL.replace('\n', "\n│ ")),
        clean_terminal(&input),
    );
}

#[test]
fn preserves_one_leading_bom_without_shifting_references() {
    let first = record(TITLE, 1, DETAIL).replace("var.subnet", "\u{feff}var.subnet");
    let second = record(TITLE, 2, DETAIL);
    let plain = first.clone() + &second;
    let framed = boxed(&first) + &boxed(&second);
    for (stream, paragraph) in [
        (plain.as_str(), DETAIL.to_string()),
        (plain.trim_start_matches('\n'), DETAIL.to_string()),
        (framed.as_str(), DETAIL.replace('\n', "\n│ ")),
    ] {
        let marked = format!("\u{feff}{stream}");
        let outcome = compress(&marked);
        // Runtime probes after stripping one BOM, then compresses the
        // original input. A second mark must still fail the probe.
        assert!(BuildLogCompressor::detect(stream));
        assert!(!BuildLogCompressor::detect(&marked));
        assert_eq!(outcome.output.matches(FIRST_DETAIL).count(), 1);
        assert_eq!(
            outcome.output.replace(FIRST_DETAIL, &paragraph),
            clean_terminal(&marked)
        );
        assert_eq!(compress(&outcome.output).output, outcome.output);
        assert!(outcome.stash_writes.is_empty());

        let doubled = format!("\u{feff}{marked}");
        assert!(!BuildLogCompressor::detect(&doubled));
        assert_eq!(compress(&doubled).output, clean_terminal(&doubled));
    }
}

#[test]
fn preserves_tabs_in_numbered_source_excerpts() {
    let reference = "[detail from this file:2]";
    let first = record(TITLE, 2, DETAIL).replace(": output", ": \toutput");
    let second = record(TITLE, 5, DETAIL).replace("= var", "=\tvar");
    for (input, detail) in [
        (first.clone() + &second, DETAIL.to_owned()),
        (
            boxed(&first) + &boxed(&second),
            DETAIL.replace('\n', "\n│ "),
        ),
    ] {
        assert!(BuildLogCompressor::detect(&input));
        let outcome = compress(&input);
        assert_eq!(outcome.recoverability, Recoverability::Lossless);
        assert!(outcome.stash_writes.is_empty());
        assert_eq!(outcome.output.matches(reference).count(), 1);
        assert_eq!(
            outcome.output.replace(reference, &detail),
            clean_terminal(&input)
        );
        assert_eq!(compress(&outcome.output).output, outcome.output);
    }
}

#[test]
fn rejects_controls_outside_source_and_other_controls_inside_it() {
    let first = record(TITLE, 1, DETAIL);
    let last = record(TITLE, 3, DETAIL);
    for invalid in [
        last.replace(": output", ": \t\u{7}output"),
        last.replace(": output", ": \t\u{85}output"),
        last.replace("  on ", "  on \t"),
        last.replace("Error: ", "Error: \t"),
        last + "\n   4: \tthis is a later paragraph\n",
    ] {
        let input = format!("{first}{first}{invalid}");
        assert!(!BuildLogCompressor::detect(&input));
        assert_eq!(compress(&input).output, input);
    }
}

#[test]
fn only_compacts_profitable_details() {
    let short_title = "Error: Short detail";
    let short_records = record(short_title, 3, "Nope.") + &record(short_title, 4, "Nope.");
    let first = record(TITLE, 1, DETAIL);
    let input = first.clone() + &record(TITLE, 2, DETAIL) + &short_records;
    let outcome = compress(&input);
    assert_eq!(outcome.operations, [BuildLogOperation::Reduction]);
    assert_eq!(
        outcome.output,
        first + &record(TITLE, 2, FIRST_DETAIL) + &short_records
    );
}

#[test]
fn limits_rewrites_and_retains_remaining_diagnostics() {
    let reference = "[detail from this file:1]";
    use super::scope::{MAX_BYTES, MAX_EDITS};

    let fixture = |line, detail| {
        format!("\nError: Same detail\n\n  on m.tf line {line}:\n{line:>4}: x\n\n{detail}\n")
    };
    let input: String = (1..=MAX_EDITS + 14)
        .map(|line| fixture(line, DETAIL))
        .collect();
    assert!(input.len() <= MAX_BYTES);
    let outcome = compress(&input);
    assert_eq!(outcome.operations, [BuildLogOperation::Reduction]);
    assert_eq!(outcome.output.matches(reference).count(), MAX_EDITS);
    assert!(outcome.output.contains(&fixture(MAX_EDITS + 1, reference)));
    assert!(outcome.output.contains(&fixture(MAX_EDITS + 2, DETAIL)));
    assert_eq!(outcome.output.replace(reference, DETAIL), input);
    assert_eq!(compress(&outcome.output).output, outcome.output);
}

#[test]
fn leaves_later_paragraphs_and_trailing_output_in_place() {
    let first = record(
        TITLE,
        1,
        &format!("{DETAIL}\n\nFirst diagnostic extra information."),
    );
    let suffix = "Second diagnostic extra information.\n\nTerraform exited with code 1.";
    let input = first.clone() + &record(TITLE, 2, &format!("{DETAIL}\n\n{suffix}"));
    let outcome = compress(&input);
    assert_eq!(outcome.operations, [BuildLogOperation::Reduction]);
    assert_eq!(
        outcome.output,
        first + &record(TITLE, 2, &format!("{FIRST_DETAIL}\n\n{suffix}"))
    );
    assert_eq!(outcome.output.replace(FIRST_DETAIL, DETAIL), input);
}

#[test]
fn shares_warnings_with_resource_addresses_and_expression_values() {
    let reference = "[detail from this file:1234]";
    let warning = |line| {
        format!(
            "\nWarning: Deprecated value\n\n  with terraform_data.sample_{line},\n  on main.tf.json line {line}:\n{line:>4}: \"input\": \"${{var.example}}\"\n    ├────────────────\n    │ var.example is {line}\n\n{DETAIL}\n"
        )
    };
    let first = warning(1234);
    let second = warning(1235);
    for (input, marker_detail) in [
        (first.clone() + &second, DETAIL.to_owned()),
        (
            boxed(&first) + &boxed(&second),
            DETAIL.replace('\n', "\n│ "),
        ),
    ] {
        assert!(BuildLogCompressor::detect(&input));
        let outcome = BuildLogCompressor.compress_with_options(
            &input,
            None,
            &RecoveryMethod::None,
            BuildLogMode::Success,
        );
        assert!(outcome.operations.contains(&BuildLogOperation::Reduction));
        assert_eq!(outcome.recoverability, Recoverability::Lossless);
        assert!(outcome.stash_writes.is_empty());
        assert_eq!(outcome.output.matches(reference).count(), 1);
        assert_eq!(
            outcome.output.replace(reference, &marker_detail),
            clean_terminal(&input)
        );
    }
}

#[test]
fn locates_the_first_matching_detail_after_unrelated_diagnostics() {
    let other = record("Warning: Different issue", 1, DETAIL);
    let first = record(TITLE, 42, DETAIL);
    let next = record(TITLE, 43, DETAIL);
    let reference = "[detail from this file:42]";
    let input = other + &first + &next;
    let output = compress(&input).output;
    assert!(output.ends_with(&record(TITLE, 43, reference)));
    assert_eq!(output.replace(reference, DETAIL), input);
    assert_eq!(compress(&output).output, output);
}

#[test]
fn locates_unique_lines_across_files_in_plain_and_boxed_diagnostics() {
    let first = record(TITLE, 42, DETAIL).replace("network.tf", "module/long name [0].tf");
    let next = record(TITLE, 2, DETAIL);
    let reference = "[detail at line 42]";
    for (input, detail) in [
        (first.clone() + &next, DETAIL.to_owned()),
        (boxed(&first) + &boxed(&next), DETAIL.replace('\n', "\n│ ")),
    ] {
        let output = compress(&input).output;
        assert_eq!(output.matches(reference).count(), 1);
        assert_eq!(output.replace(reference, &detail), clean_terminal(&input));
        assert_eq!(compress(&output).output, output);
    }
}

#[test]
fn falls_back_to_ordinals_for_ambiguous_or_distant_targets() {
    let pair = record(TITLE, 1, DETAIL) + &record(TITLE, 2, DETAIL);
    let same_line = record(TITLE, 1, DETAIL) + &record(TITLE, 1, DETAIL);
    // A later warning on the same source line makes the earlier target ambiguous.
    for input in [
        pair.clone() + &record("Warning: Different issue", 1, "Check this value."),
        same_line.replacen("network.tf", "module/network.tf", 1),
        same_line.replacen("network.tf", "Network.tf", 1),
        pair.replacen("network.tf", "module/network.tf", 1)
            + &record("Warning: Different issue", 1, "Check this value."),
        record(TITLE, 1_000_000, DETAIL) + &record(TITLE, 2, DETAIL),
    ] {
        let output = compress(&input).output;
        assert_eq!(output.matches(ORDINAL).count(), 1);
        assert_eq!(output.replace(ORDINAL, DETAIL), input);
    }
}

#[test]
fn compares_file_names_without_repeating_them_in_references() {
    let other = record("Warning: Different issue", 1, "Check this value.");
    let pair = record(TITLE, 1, DETAIL) + &record(TITLE, 2, DETAIL);
    let input = other + &pair.replace("network.tf", "module/long name [0].tf");
    let output = compress(&input).output;
    assert_eq!(output.matches(FIRST_DETAIL).count(), 1);
    assert_eq!(output.replace(FIRST_DETAIL, DETAIL), input);
}

#[test]
fn skips_streams_with_existing_detail_references() {
    for marker in [FIRST_DETAIL, "[detail at line 1]", ORDINAL] {
        let input =
            record(TITLE, 1, DETAIL) + &record(TITLE, 2, DETAIL) + &record(TITLE, 3, marker);
        assert_eq!(compress(&input).output, input);
    }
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
fn rejects_boxed_diagnostics_between_plain_records() {
    let first = record("Warning: A different diagnostic", 1, DETAIL);
    let middle = boxed(&record(TITLE, 2, "A different explanation."));
    let repeated = record(TITLE, 3, DETAIL) + &record(TITLE, 4, DETAIL);
    let clean = clean_terminal(&middle);
    let clipped = clean.trim_start_matches("╷\n").trim_end_matches("╵\n");
    for frame in [middle.as_str(), clipped] {
        let input = format!("{first}\n{frame}{repeated}");
        assert!(!BuildLogCompressor::detect(&input));
        assert_eq!(compress(&input).output, clean_terminal(&input));
    }
}

#[test]
fn retains_a_box_immediately_after_each_repeated_plain_detail() {
    let frame = boxed(&record(TITLE, 2, "A different explanation."));
    let pair = record(TITLE, 1, DETAIL) + &frame;
    let input = format!("{pair}{pair}").replace('\n', "\r\n");
    assert_eq!(compress(&input).output, clean_terminal(&input));
}

#[test]
fn preserves_crlf_between_diagnostics() {
    let input = (record(TITLE, 1, DETAIL) + &record(TITLE, 2, DETAIL)).replace('\n', "\r\n");
    let outcome = compress(&input);
    assert_eq!(outcome.operations, [BuildLogOperation::Reduction]);
    assert_eq!(
        outcome
            .output
            .replace(FIRST_DETAIL, &DETAIL.replace('\n', "\r\n")),
        input,
    );
}
