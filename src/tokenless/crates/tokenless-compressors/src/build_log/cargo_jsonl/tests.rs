use tokenless_ccr::RecoveryMethod;

use crate::Recoverability;
use crate::build_log::{BuildLogCompressor, BuildLogMode, BuildLogOperation, BuildLogOutcome};

use super::{HEADER, scope};
use serde_json::Value;

const DEV_PROFILE: &str = r#"{"opt_level":"0","debuginfo":0,"debug_assertions":true,"overflow_checks":true,"test":false}"#;
const REORDERED_PROFILE: &str = r#"{"test":false,"overflow_checks":true,"debug_assertions":true,"debuginfo":0,"opt_level":"\u0030"}"#;

fn artifact(profile: &str) -> String {
    format!(
        "{{\"reason\":\"compiler-artifact\",\"package_id\":\"path+file:///workspace#0.1.0\",\"profile\":{profile},\"filenames\":[\"/workspace/target/lib.rlib\"]}}\n"
    )
}

fn compress(input: &str) -> BuildLogOutcome {
    BuildLogCompressor.compress_with_options(
        input,
        None,
        &RecoveryMethod::None,
        BuildLogMode::DiagnosticFailure,
    )
}

fn expand(output: &str, profiles: &[&str]) -> String {
    let mut lines = output.split_inclusive('\n');
    let mut restored = String::new();
    while let Some(line) = lines.next() {
        let Some(header) = line.strip_prefix(HEADER) else {
            restored.push_str(line);
            continue;
        };
        let dictionary: Value = serde_json::from_str(header).unwrap();
        for _ in 0..dictionary["rows"].as_u64().unwrap() {
            let row = lines.next().unwrap();
            if row.starts_with(r#"{"reason":"compiler-artifact","#)
                && let Some((before, rest)) = row.split_once(",\"profile\":")
            {
                let end = rest.bytes().take_while(u8::is_ascii_digit).count();
                if end != 0 {
                    let id: usize = rest[..end].parse().unwrap();
                    restored.push_str(before);
                    restored.push_str(",\"profile\":");
                    restored.push_str(profiles[id - 1]);
                    restored.push_str(&rest[end..]);
                    continue;
                }
            }
            restored.push_str(row);
        }
    }
    restored
}

#[test]
fn shares_exact_profile_literals_and_preserves_interleaved_messages() {
    let script = "{\"reason\":\"build-script-executed\",\"out_dir\":\"/workspace/out\"}\r\n";
    let diagnostics = concat!(
        r#"{"reason":"compiler-message","message":{"rendered":"error[E0308]: src/main.rs:9\n","level":"error"}}"#,
        "\r\n"
    );
    let artifact_crlf = artifact(DEV_PROFILE).replace('\n', "\r\n");
    let input = script.to_owned()
        + &artifact_crlf
        + diagnostics
        + &artifact(REORDERED_PROFILE)
        + &artifact_crlf.repeat(5)
        + &artifact(REORDERED_PROFILE).repeat(5)
        + "{\"reason\":\"build-finished\",\"success\":false}\n";
    let result = compress(&input);
    assert_eq!(result.operations, [BuildLogOperation::Reduction]);
    assert_eq!(result.recoverability, Recoverability::Lossless);
    assert!(result.stash_writes.is_empty());
    assert!(result.output.contains(script));
    assert!(result.output.contains(diagnostics));
    assert!(result.output.starts_with(&format!(
        "{HEADER}{{\"rows\":15,\"profiles\":[{DEV_PROFILE},{REORDERED_PROFILE}]}}\n"
    )));
    assert_eq!(
        expand(&result.output, &[DEV_PROFILE, REORDERED_PROFILE]),
        input
    );
    assert_eq!(compress(&result.output).output, result.output);
}

#[test]
fn diagnostic_mask_splits_blocks_without_losing_adjacent_reductions() {
    let diagnostics = concat!(
        r#"{"reason":"compiler-message","message":{"rendered":"error[E0308]: src/main.rs:9\n","level":"error"}}"#,
        "\n"
    );
    let artifact = artifact(DEV_PROFILE);
    let input = artifact.repeat(8) + diagnostics + &artifact.repeat(8);
    let lines: Vec<_> = input.split_inclusive('\n').collect();
    let mut mask = vec![false; lines.len()];
    mask[8] = true;

    let edits = super::plan(&lines, &mask);
    let ranges: Vec<_> = edits.iter().map(|edit| edit.start..edit.end).collect();
    assert_eq!(ranges, [0..8, 9..17]);
    let compact = format!(
        "{}{diagnostics}{}",
        edits[0].replacement, edits[1].replacement
    );
    assert_eq!(expand(&compact, &[DEV_PROFILE]), input);
}

#[test]
fn keeps_controls_and_failure_evidence_between_native_blocks() {
    let diagnostic = concat!(
        r#"{"reason":"compiler-message","message":{"rendered":"thread main panicked at src/lib.rs:2\n","level":"error"}}"#,
        "\n"
    );
    let rows = artifact(DEV_PROFILE).repeat(16);
    for separator in [
        diagnostic,
        "\x1b[33mnote: waiting for other jobs\x1b[0m\r\n",
    ] {
        let input = format!("{rows}{separator}{rows}");
        let result = compress(&input);
        assert_eq!(result.operations, [BuildLogOperation::Reduction]);
        assert_eq!(result.output.matches(HEADER).count(), 2);
        assert!(result.output.contains(&format!("{separator}{HEADER}")));
        assert_eq!(expand(&result.output, &[DEV_PROFILE]), input);
        assert_eq!(compress(&result.output).output, result.output);
    }
}

#[test]
fn preserves_a_leading_mark_and_trailing_terminal_bytes() {
    let rows = artifact(DEV_PROFILE).repeat(16);
    let input = format!("\u{feff}{rows}\x1b[31mnote\x1b[0m\n");
    let result = compress(&input);
    assert_eq!(result.operations, [BuildLogOperation::Reduction]);
    assert!(result.output.starts_with('\u{feff}'));
    assert_eq!(expand(&result.output, &[DEV_PROFILE]), input);
    assert_eq!(compress(&result.output).output, result.output);
}

#[test]
fn bounds_blocks_and_leaves_fenced_and_partial_records_verbatim() {
    let row = artifact(DEV_PROFILE);
    let fenced = format!("~~~json\n{}~~~\n", row.repeat(8));
    let incomplete = row.trim_end_matches('\n');
    let input = row.repeat(scope::MAX_ROWS + 8) + &fenced + incomplete;
    let result = compress(&input);
    assert_eq!(result.output.matches(HEADER).count(), 2);
    assert!(result.output.starts_with(&format!(
        "{HEADER}{{\"rows\":{},\"profiles\":[{DEV_PROFILE}]}}\n",
        scope::MAX_ROWS
    )));
    assert!(result.output.contains(&fenced));
    assert!(result.output.ends_with(incomplete));
    assert_eq!(expand(&result.output, &[DEV_PROFILE]), input);
}

#[test]
fn escaped_package_ids_keep_their_original_spelling() {
    for id in [r"C:\\tmp\\demo#0.1.0", r"path\u002bfile:///workspace#0.1.0"] {
        let row = artifact(DEV_PROFILE).replace("path+file:///workspace#0.1.0", id);
        let input = row.repeat(8);
        assert!(BuildLogCompressor::detect_cargo_jsonl(&input));
        let result = compress(&input);
        assert!(result.output.starts_with(HEADER));
        assert_eq!(expand(&result.output, &[DEV_PROFILE]), input);
    }
}

#[test]
fn cargo_progress_is_verbatim_and_does_not_count_as_an_event() {
    let row = artifact(DEV_PROFILE);
    let check = "    Checking demo-core v1.2.3 (/work/tree with spaces)\r\n";
    let build = "   Compiling demo_sys v0.4.0-rc.1+build.2\n";
    for prefix in [
        format!("\u{feff}{check}"),
        format!("{build}{check}"),
        format!("{row}{build}"),
    ] {
        let input = prefix.clone() + &row.repeat(12);
        assert!(super::detect(&input));
        let result = compress(&input);
        assert!(result.output.starts_with(&format!("{prefix}{HEADER}")));
        assert_eq!(expand(&result.output, &[DEV_PROFILE]), input);
        assert_eq!(compress(&result.output).output, result.output);
    }

    assert!(!super::detect(&format!("{check}{row}{build}")));
    let full_head = check.repeat(scope::MAX_BYTES / check.len() + 1);
    assert!(!super::detect(&(full_head + &row.repeat(12))));
}

#[test]
fn cargo_progress_does_not_skip_arbitrary_text_or_malformed_records() {
    let row = artifact(DEV_PROFILE);
    for stop in [
        "    Checking local docs",
        "    Checking demo v1.0.0 in an example",
        "   Compiling demo v2",
        "   Compiling example vNext",
        "   Compiling demo v1.2.3+",
        "    Checking <demo> v1.2.3",
        "    Checking example v1.0.0\x1b[0m",
        "warning: check the next block",
        "~~~json",
        r#"{"reason":"compiler-artifact"}"#,
    ] {
        let input = format!("   Compiling demo v1.0.0\n{row}{stop}\n{}", row.repeat(8));
        assert!(!super::detect(&input), "{stop}");
    }
}

#[test]
fn leaves_single_records_and_invalid_artifacts_untouched() {
    let row = artifact(DEV_PROFILE);
    let repeated_member = row.replace(
        ",\"filenames\":",
        &format!(",\"profile\":{DEV_PROFILE},\"filenames\":"),
    );
    for input in [
        row.clone(),
        row.clone() + row.trim_end_matches('\n'),
        format!("\u{feff}\u{feff}{}", row.repeat(8)),
        repeated_member + &row,
        row.replace("path+file:///workspace#0.1.0", "").repeat(4),
        row.replace(r#""path+file:///workspace#0.1.0""#, "null")
            .repeat(4),
        artifact("7") + &row,
        format!("~~~json\n{}~~~\n", row.repeat(3)),
        "{\"reason\":\"build-finished\",\"success\":false}\n".repeat(2),
    ] {
        assert!(!BuildLogCompressor::detect_cargo_jsonl(&input));
        assert_eq!(compress(&input).output, input);
    }
}

#[test]
fn finds_profile_after_nested_fields_and_escaped_strings() {
    let input = format!(
        r#"{{"reason":"compiler-artifact","target":{{"profile":99,"name":"demo \"{{,}}"}},"profile":{DEV_PROFILE},"filenames":[]}}"#
    );
    assert_eq!(super::profile_literal(&input), Some(DEV_PROFILE));
}
