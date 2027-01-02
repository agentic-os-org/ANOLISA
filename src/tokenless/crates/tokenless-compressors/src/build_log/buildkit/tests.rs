use tokenless_ccr::{InMemoryStore, RecoveryMethod, StashStore};
use tokenless_protocol::estimate_tokens;

use super::{HEADER, MAX_FIELDS, record};
use crate::Recoverability;
use crate::build_log::{BuildLogCompressor, BuildLogMode};

const COLD: &str = include_str!("../../../tests/fixtures/build_logs/buildkit/cold-plain.txt");
const CACHED: &str = include_str!("../../../tests/fixtures/build_logs/buildkit/cached-plain.txt");
const MULTI: &str =
    include_str!("../../../tests/fixtures/build_logs/buildkit/multi-stage-plain.txt");
const FAILURE: &str =
    include_str!("../../../tests/fixtures/build_logs/buildkit/failed-copy-plain.txt");
const PUBLIC_DOCS: &str =
    include_str!("../../../tests/fixtures/build_logs/buildkit/public-docs-plain.txt");
const METADATA_IMAGE: &str =
    include_str!("../../../tests/fixtures/build_logs/buildkit/metadata-image-plain.txt");
const LATE_PACKAGE: &str =
    include_str!("../../../tests/fixtures/build_logs/buildkit/late-package-plain.txt");

fn expand_template(pattern: &str, fields: &[&str], output: &mut String) {
    let mut chars = pattern.chars().peekable();
    while let Some(ch) = chars.next() {
        match ch {
            '{' | '}' if chars.peek() == Some(&ch) => {
                output.push(ch);
                chars.next();
            }
            '{' => {
                let index = chars
                    .by_ref()
                    .take_while(|&ch| ch != '}')
                    .collect::<String>()
                    .parse::<usize>()
                    .unwrap();
                output.push_str(fields[index]);
            }
            '}' => panic!("unescaped closing brace"),
            _ => output.push(ch),
        }
    }
}

fn expand(content: &str) -> String {
    let mut output = String::new();
    let mut rows = content.split_inclusive('\n');
    while let Some(row) = rows.next() {
        if let Some(metadata) = row.strip_prefix(HEADER) {
            let metadata: serde_json::Value = serde_json::from_str(metadata).unwrap();
            let dictionary = metadata["templates"].as_array().unwrap();
            for _ in 0..metadata["rows"].as_u64().unwrap() {
                let row = rows.next().unwrap().strip_suffix('\n').unwrap();
                let mut fields = row.split('\t');
                let template = fields.next().unwrap().parse::<usize>().unwrap();
                expand_template(
                    dictionary[template].as_str().unwrap(),
                    &fields.collect::<Vec<_>>(),
                    &mut output,
                );
            }
        } else {
            output.push_str(row);
        }
    }
    output
}

#[test]
fn reconstructs_native_cold_and_cached_builds_without_stash() {
    for source in [COLD, CACHED] {
        assert!(BuildLogCompressor::detect(source));
        let outcome = BuildLogCompressor.compress(source, None);
        assert!(outcome.output.contains(HEADER));
        assert_eq!(expand(&outcome.output), source);
        assert!(outcome.output.len() < source.len());
        assert!(estimate_tokens(&outcome.output) < estimate_tokens(source));
        assert!(outcome.stash_writes.is_empty());
        assert_eq!(outcome.recoverability, Recoverability::Lossless);
        assert_eq!(
            BuildLogCompressor.compress(&outcome.output, None).output,
            outcome.output
        );
    }
}

#[test]
fn preserves_color_in_buildkit_output_across_repeated_passes() {
    let source = COLD.replacen(
        "#1 DONE",
        "#1 0.005 \x1b[33mwarning: check the context\x1b[0m\n#1 DONE",
        1,
    );
    let outcome = BuildLogCompressor.compress(&source, None);
    assert!(outcome.output.contains(HEADER));
    assert_eq!(expand(&outcome.output), source);
    assert!(outcome.stash_writes.is_empty());
    assert_eq!(
        BuildLogCompressor.compress(&outcome.output, None).output,
        outcome.output
    );
}

#[test]
fn keeps_buildkit_outputs_lossless_with_a_live_stash() {
    let store = InMemoryStore::new();
    for source in [COLD, CACHED, MULTI, PUBLIC_DOCS, METADATA_IMAGE] {
        let outcome =
            BuildLogCompressor.compress_with_recovery(source, Some(&store), &RecoveryMethod::Shell);
        assert_eq!(outcome.recoverability, Recoverability::Lossless);
        assert!(outcome.stash_writes.is_empty());
        assert!(store.is_empty());
        assert_eq!(expand(&outcome.output), source);
    }
}

#[test]
fn preserves_native_interleaved_builds_and_failed_copy_diagnostics() {
    let interleaved = BuildLogCompressor.compress(MULTI, None);
    assert!(interleaved.output.contains(HEADER));
    assert!(estimate_tokens(&interleaved.output) < estimate_tokens(MULTI));
    assert_eq!(expand(&interleaved.output), MULTI);
    assert_eq!(
        BuildLogCompressor
            .compress(&interleaved.output, None)
            .output,
        interleaved.output
    );
    let failed = BuildLogCompressor.compress_with_options(
        FAILURE,
        None,
        &RecoveryMethod::Shell,
        BuildLogMode::DiagnosticFailure,
    );
    assert_eq!(failed.output, FAILURE);
    assert!(failed.stash_writes.is_empty());
}

#[test]
fn interleaved_progress_needs_the_same_step_and_title_to_finish_in_the_block() {
    let missing = MULTI.replace("#6 DONE 0.3s", "#6 ...");
    let renamed = MULTI.replacen("[compile  2/12]", "[other  2/12]", 1);
    let different_id = MULTI
        .replacen("#6 [compile", "#60 [compile", 1)
        .replacen("#6 ...", "#60 ...", 1);
    for source in [missing, renamed, different_id] {
        assert_ne!(source, MULTI);
        assert_eq!(BuildLogCompressor.compress(&source, None).output, source);
    }
}

#[test]
fn compacts_distinct_instructions_in_the_public_documentation_build() {
    let source = PUBLIC_DOCS.replace("/documentation/", "/documentation/{public}/");
    let outcome = BuildLogCompressor.compress(&source, None);
    assert!(outcome.output.contains(HEADER));
    assert_eq!(expand(&outcome.output), source);
    assert!(estimate_tokens(&outcome.output) < estimate_tokens(&source));
    assert!(outcome.stash_writes.is_empty());
}

#[test]
fn leaves_clipped_and_non_lf_captures_unchanged() {
    let (clipped, _) = COLD
        .split_once("#28 exporting to client directory")
        .unwrap();
    for source in [clipped, &COLD.replace('\n', "\r\n")] {
        assert_eq!(BuildLogCompressor.compress(source, None).output, source);
    }
}

#[test]
fn compacts_a_finished_image_export_with_a_metadata_trailer() {
    let outcome = BuildLogCompressor.compress(METADATA_IMAGE, None);
    assert!(outcome.output.contains(HEADER));
    assert_eq!(expand(&outcome.output), METADATA_IMAGE);
    assert!(outcome.stash_writes.is_empty());
}

#[test]
fn metadata_completion_does_not_replace_export_completion() {
    let no_export_done = METADATA_IMAGE.replacen("#28 DONE 6.3s\n", "", 1);
    let wrong_metadata_id = METADATA_IMAGE.replace("#29 DONE 0.0s", "#28 DONE 0.0s");
    assert_eq!(
        no_export_done.lines().count() + 1,
        METADATA_IMAGE.lines().count()
    );
    assert!(no_export_done.ends_with('\n'));
    assert_ne!(wrong_metadata_id, METADATA_IMAGE);
    for clipped in [no_export_done, wrong_metadata_id] {
        assert_eq!(BuildLogCompressor.compress(&clipped, None).output, clipped);
    }
}

#[test]
fn compacted_failure_identifies_the_stage_and_location_from_its_footer() {
    let outcome = BuildLogCompressor.compress_with_options(
        LATE_PACKAGE,
        None,
        &RecoveryMethod::Shell,
        BuildLogMode::DiagnosticFailure,
    );
    let mut headers = outcome
        .output
        .lines()
        .filter_map(|line| line.strip_prefix(HEADER));
    let first: serde_json::Value = serde_json::from_str(headers.next().unwrap()).unwrap();
    assert_eq!(first["failed_stage"], "package");
    assert_eq!(first["dockerfile_location"], "Dockerfile:28");
    assert_eq!(
        first["failure_output"][0],
        "0.223 validation failed: /input/payload.txt is empty"
    );
    assert!(headers.all(|header| !header.contains("\"failed_stage\"")));
    assert!(estimate_tokens(&outcome.output) < estimate_tokens(LATE_PACKAGE));
    assert!(outcome.stash_writes.is_empty());
    assert_eq!(expand(&outcome.output), LATE_PACKAGE);
}

#[test]
fn ambiguous_failure_locations_do_not_add_a_context_hint() {
    let wrong_location = LATE_PACKAGE.replace("Dockerfile:28", "Dockerfile:999");
    let duplicate_location = LATE_PACKAGE.replace("Dockerfile:28", "Dockerfile:28\nDockerfile:999");
    for clipped in [wrong_location, duplicate_location] {
        let outcome = BuildLogCompressor.compress_with_options(
            &clipped,
            None,
            &RecoveryMethod::Shell,
            BuildLogMode::DiagnosticFailure,
        );
        assert!(!outcome.output.contains("\"failed_stage\""));
        assert_eq!(expand(&outcome.output), clipped);
    }
}

#[test]
fn limits_fields_including_the_completion_time() {
    let title = format!("#1 [1/2] RUN echo{}\n", " 0".repeat(MAX_FIELDS - 4));
    let done = "#1 DONE 0.1s\n";
    let (at_limit, _) = record(&[&title, done]).unwrap();
    assert_eq!(at_limit.fields.len(), MAX_FIELDS);

    let longer = title.replacen('\n', " 0\n", 1);
    let (cached, _) = record(&[&longer, "#1 CACHED\n"]).unwrap();
    assert_eq!(cached.fields.len(), MAX_FIELDS);
    assert!(record(&[&longer, done]).is_none());
}

#[test]
fn keeps_quoted_buildkit_blocks_literal() {
    let (steps, footer) = COLD.split_once("#28 exporting").unwrap();
    let metadata = r##"{"rows":1,"templates":["#{0} [1/1] COPY a b\n#{0} CACHED\n"]}"##;
    let transcript = |quote: &str| format!("{steps}{quote}#28 exporting{footer}");
    for quote in [
        format!("~~~text\n{HEADER}{metadata}\n0\t7\n~~~\n"),
        format!("~~~\n{HEADER}{{\n~~~\n"),
        format!("{HEADER}{metadata}\t\n0\t7\n"),
    ] {
        let source = transcript(&quote);
        let outcome = BuildLogCompressor.compress(&source, None);
        assert_eq!(outcome.output, source, "quoted input {quote:?}");
    }

    let inline = transcript(&format!("previous: {HEADER}{metadata}\n0\t7\n"));
    let compacted = BuildLogCompressor.compress(&inline, None);
    assert!(compacted.output.len() < inline.len());
    assert_eq!(expand(&compacted.output), inline);
}

#[test]
fn keeps_opaque_rows_fences_and_literal_braces() {
    let fenced = concat!(
        "```text\n",
        "#45 [1/2] RUN chmod 755 /example\n",
        "#45 DONE 0.0s\n",
        "```\n"
    );
    let source = COLD
        .replace("/logs/chunk", "/logs/${APP_VERSION}/{debug,release}/chunk")
        .replace("#4 DONE 0.1s", "#99 DONE 0.1s")
        .replace("#28 exporting", &format!("{fenced}#28 exporting"));
    let outcome = BuildLogCompressor.compress(&source, None);
    assert!(outcome.output.contains(HEADER));
    assert!(
        outcome
            .output
            .contains("{{ and }} are literal braces in patterns")
    );
    assert!(
        outcome
            .output
            .contains("${{APP_VERSION}}/{{debug,release}}")
    );
    assert!(outcome.output.contains(fenced));
    assert!(outcome.output.contains("#99 DONE 0.1s"));
    assert_eq!(expand(&outcome.output), source);
}
