use tokenless_ccr::RecoveryMethod;

use crate::Recoverability;
use crate::build_log::{BuildLogCompressor, BuildLogMode, BuildLogOperation, BuildLogOutcome};

use super::{HEADER, scope};

const LEDGER: &str = r#""example.com/tokenless/evaluation/agents/diagnostic-output/ledger""#;
const QUOTES: &str = r#""example.com/tokenless/evaluation/agents/diagnostic-output/quotes""#;

fn event(action: &str, package: &str) -> String {
    format!("{{\"Action\":\"{action}\",\"Package\":{package}}}\n")
}

fn compress(input: &str) -> BuildLogOutcome {
    BuildLogCompressor.compress_with_options(
        input,
        None,
        &RecoveryMethod::None,
        BuildLogMode::DiagnosticFailure,
    )
}

// Reconstruct with the source package literals, including JSON escapes.
// The dictionary is checked separately against these literals.
fn expand(output: &str, packages: &[&str]) -> String {
    let mut text = String::new();
    for line in output.split_inclusive('\n') {
        if line.starts_with(HEADER) {
            continue;
        }
        if let Some((prefix, tail)) = line.split_once("\"Package\":") {
            let digits = tail.bytes().take_while(u8::is_ascii_digit).count();
            if digits != 0 {
                let id: usize = tail[..digits].parse().unwrap();
                text.push_str(prefix);
                text.push_str("\"Package\":");
                text.push_str(packages[id - 1]);
                text.push_str(&tail[digits..]);
                continue;
            }
        }
        text.push_str(line);
    }
    text
}

#[test]
fn shares_interleaved_package_literals_without_losing_events_or_newlines() {
    const ESCAPED: &str =
        r#""example.com/tokenless/evaluation/agents/diagnostic-output/\u006cedger""#;
    let timed_start = format!(
        "{{\"Time\":\"2026-12-10T12:00:00.001Z\",\"Action\":\"start\",\"Package\":{ESCAPED}}}\r\n"
    );
    let output = format!(
        "{{\"Action\":\"output\",\"Package\":{ESCAPED},\"Test\":\"TestLedger/entry-01\",\"Output\":\"reported \\\"Package\\\":2\\r\\n\"}}\r\n"
    );
    let input = timed_start
        + &event("start", QUOTES)
        + &event("run", ESCAPED)
        + &output
        + &event("pass", QUOTES);
    assert!(BuildLogCompressor::detect(&input));
    let result = compress(&input);
    assert_eq!(result.operations, [BuildLogOperation::Reduction]);
    assert_eq!(result.recoverability, Recoverability::Lossless);
    assert!(result.stash_writes.is_empty());
    assert!(result.output.starts_with(&format!(
        "{HEADER}{{\"rows\":5,\"packages\":[{ESCAPED},{QUOTES}]}}\n"
    )));
    assert_eq!(expand(&result.output, &[ESCAPED, QUOTES]), input);
    assert_eq!(compress(&result.output).output, result.output);
}

#[test]
fn keeps_go_126_failure_output_and_panic_stack_verbatim() {
    // Verbatim excerpts from Go 1.26.5's go test -json -count=1 -trimpath
    // output. One package emits a multiline error and another panics.
    let input = include_str!("fixtures/go1_26_failures.jsonl");
    let result = compress(input);
    let diagnostics = |text: &str| {
        text.lines()
            .filter(|line| {
                line.contains(r#""Action":"output""#) || line.contains(r#""Action":"fail""#)
            })
            .map(str::to_owned)
            .collect::<Vec<_>>()
    };
    assert_eq!(result.operations, [BuildLogOperation::Reduction]);
    assert_eq!(result.output.matches(HEADER).count(), 1);
    assert_eq!(diagnostics(&result.output), diagnostics(input));
    assert_eq!(expand(&result.output, &[LEDGER, QUOTES]), input);
}

#[test]
fn styled_failures_protect_prior_output_without_rewriting_terminal_bytes() {
    let failed = event("output", LEDGER).repeat(8);
    let other = event("output", QUOTES).repeat(8);
    let prefix = event("start", LEDGER) + &event("start", QUOTES) + &failed + &other;
    let failure = event("fail", LEDGER);

    for styled in [
        format!("\x1b[31m{}\x1b[0m\r\n", failure.trim_end()),
        failure.replace("fail", "\x1b[1mfail\x1b[m"),
    ] {
        let input = format!("{prefix}{styled}");
        let result = compress(&input);
        assert!(result.output.contains(&failed));
        assert!(!result.output.contains(&other));
        assert!(result.output.ends_with(&styled));
        assert_eq!(expand(&result.output, &[QUOTES]), input);
    }
}

#[test]
fn oversized_failure_protects_only_its_packages_output() {
    let failed = event("output", LEDGER).repeat(8);
    let other = event("output", QUOTES).repeat(8);
    let prefix = event("start", LEDGER) + &event("start", QUOTES) + &failed + &other;
    let name = "x".repeat(scope::MAX_LINE_BYTES);
    let failure = format!(r#"{{"Action":"fail","Package":{LEDGER},"Test":"{name}"}}"#);

    for ending in ["\n", "\r\n", ""] {
        let input = format!("{prefix}{failure}{ending}");
        let result = compress(&input);
        assert!(result.output.contains(&failed));
        assert!(!result.output.contains(&other));
        assert!(result.output.ends_with(&format!("{failure}{ending}")));
        assert_eq!(expand(&result.output, &[QUOTES]), input);
    }
}

#[test]
fn keeps_leading_and_interleaved_build_events_in_place() {
    let build_output = concat!(
        r#"{"ImportPath":"","Action":"build-output","Output":"quotes.go:3: invalid balance\n"}"#,
        "\r\n"
    );
    let build_failed = format!("{{\"ImportPath\":{QUOTES},\"Action\":\"build-fail\"}}\n");
    let prefix = build_output.to_owned() + &event("start", LEDGER) + &build_failed;
    let input = prefix.clone() + &event("run", LEDGER).repeat(16) + &event("pass", LEDGER);

    assert!(BuildLogCompressor::detect(&input));
    let result = compress(&input);
    assert_eq!(result.operations, [BuildLogOperation::Reduction]);
    assert!(result.output.starts_with(&format!("{prefix}{HEADER}")));
    assert_eq!(expand(&result.output, &[LEDGER]), input);
}

#[test]
fn respects_row_bounds_and_keeps_mixed_text_and_partial_records() {
    let mut input = event("start", LEDGER) + &event("run", LEDGER).repeat(scope::MAX_ROWS + 8);
    let fenced = format!("~~~json\n{}~~~\n", event("output", LEDGER).repeat(10));
    input.push_str(&fenced);
    input.push_str("Go completed output replay.\n");
    let tail = event("pass", LEDGER);
    input.push_str(tail.trim_end_matches('\n'));
    let result = compress(&input);
    assert_eq!(result.output.matches(HEADER).count(), 2);
    assert!(result.output.starts_with(&format!(
        "{HEADER}{{\"rows\":{},\"packages\":[{LEDGER}]}}\n",
        scope::MAX_ROWS
    )));
    assert!(result.output.contains(&fenced));
    assert!(result.output.ends_with(tail.trim_end_matches('\n')));
    assert_eq!(expand(&result.output, &[LEDGER]), input);
}

#[test]
fn requires_a_native_start_and_rejects_unprofitable_packages() {
    let short = event("start", r#""p""#) + &event("pass", r#""p""#);
    assert!(BuildLogCompressor::detect(&short));
    assert_eq!(compress(&short).output, short);

    for input in [
        event("start", LEDGER),
        event("start", LEDGER) + event("pass", LEDGER).trim_end_matches('\n'),
        event("run", LEDGER) + &event("pass", LEDGER),
        format!(
            "~~~json\n{}~~~\n",
            event("start", LEDGER) + &event("pass", LEDGER)
        ),
        format!("{{\"Action\":\"build-output\",\"ImportPath\":{LEDGER}}}\n"),
    ] {
        assert!(!BuildLogCompressor::detect(&input));
        assert_eq!(compress(&input).output, input);
    }
}

#[test]
fn validates_the_entire_event_before_sharing_package_names() {
    for tail in [
        r#""Output":"unfinished"#,
        r#""Test":"\uD800""#,
        r#""Extra":{"broken":}"#,
        r#""Elapsed":1e999"#,
    ] {
        for action in ["run", "output", "fail"] {
            let row = format!(r#"{{"Action":"{action}","Package":{LEDGER},{tail}}}"#);
            assert!(super::event(&row).is_none(), "{row}");
        }
    }
}

#[test]
fn keeps_output_type_semantics_for_native_and_extended_events() {
    for (fields, diagnostic) in [
        (r#""OutputType":"frame""#, false),
        (r#""OutputType":"error""#, true),
        (r#""Extra":true,"OutputType":"error-continue""#, true),
        (r#""Output\u0054ype":"err\u006fr""#, true),
        (r#""OutputType":"error","OutputType":"frame""#, false),
        (r#""Extra":{"OutputType":"error"}"#, false),
    ] {
        let row = format!(r#"{{"Action":"output","Package":{LEDGER},{fields}}}"#);
        assert_eq!(super::event(&row).unwrap().diagnostic, diagnostic, "{row}");
    }
}
