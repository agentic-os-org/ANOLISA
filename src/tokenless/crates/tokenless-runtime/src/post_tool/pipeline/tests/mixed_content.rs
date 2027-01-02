use crate::post_tool::content::{MAX_SCAN_BYTES, MAX_SCAN_LINES};

use super::embedded_html::{embedded_document, rich_text};
use super::*;

fn mixed_config() -> PostToolPipelineConfig {
    let mut config = build_log_config();
    config.force_json = false;
    config.mixed_content_enabled = true;
    config
}

fn mixed_json_region(records: usize) -> String {
    // Pretty-printed: the mixed route must show the same compaction
    // behavior the standalone JSON route has on this shape.
    serde_json::to_string_pretty(
        &(0..records)
            .map(|index| {
                serde_json::json!({
                    "id": index,
                    "message": format!("record-{index}-{}", "x".repeat(60)),
                })
            })
            .collect::<Vec<_>>(),
    )
    .unwrap()
}

fn mixed_tabular_region(rows: usize) -> String {
    (0..rows)
        .map(|i| format!("{i},record-{i}-{}", "payload ".repeat(8)))
        .collect::<Vec<_>>()
        .join("\r\n")
}

#[test]
fn regions_are_recognized_inside_prose_and_reconstructed_in_order() {
    let table = mixed_tabular_region(40);
    // A bare table stays a whole-content route (or passes through with no
    // verifiable boundary), so the mixed fixture uses an explicit fence.
    let input = format!(
        "Request complete, status 200 OK.\n\n```csv\n{table}\r\n```\r\n\r\nFollow-up diagnostics pending.\n"
    );
    assert_eq!(detect(&input), ContentType::PlainText);
    let found = mixed::regions(&input);
    assert_eq!(found.len(), 1);
    assert_eq!(found[0], (&table[..], mixed::RegionKind::Tabular));

    let run = PostToolPipeline::run(&request(&input), &mixed_config(), None);
    assert_eq!(run.response.disposition, Disposition::Applied);
    assert_eq!(run.response.content_type, Some(ContentType::PlainText));
    assert_eq!(
        run.response.applied_operations,
        [AppliedOperation::TabularCompaction]
    );
    // Surrounding prose, fence lines and separators are byte-for-byte.
    assert!(
        run.response
            .output
            .starts_with("Request complete, status 200 OK.\n\n```csv\n")
    );
    assert!(
        run.response
            .output
            .ends_with("\r\n\r\nFollow-up diagnostics pending.\n")
    );
    // Cells survive; only formatting compacted.
    assert!(run.response.output.contains(&table.replace("\r\n", "\n")));
}

#[test]
fn fenced_json_region_compresses_and_keeps_its_fence() {
    let body = mixed_json_region(60);
    let input = format!("```json\n{body}\n```\n");
    assert_eq!(detect(&input), ContentType::PlainText);
    let run = PostToolPipeline::run(&request(&input), &mixed_config(), None);
    assert_eq!(run.response.disposition, Disposition::Applied);
    let output = &run.response.output;
    assert!(output.starts_with("```json\n"), "{output}");
    assert!(output.ends_with("\n```\n"), "{output}");
    // The body is still valid JSON with every record present.
    let inner = output
        .trim_start_matches("```json\n")
        .trim_end_matches("\n```\n");
    let value: serde_json::Value = serde_json::from_str(inner).unwrap();
    assert_eq!(value.as_array().unwrap().len(), 60);
}

#[test]
fn fenced_json_relabeled_toon_together_with_its_body() {
    // A large uniform array is TOON's best case; standalone JSON with the
    // same body must take the same route under the same policy.
    let body = serde_json::to_string(
        &(0..200)
            .map(|i| serde_json::json!({"id": i, "score": i * 3, "flag": true}))
            .collect::<Vec<_>>(),
    )
    .unwrap();
    let standalone = body.clone();
    let mut config = mixed_config();
    config.allow_toon = true;
    config.min_toon_chars = 0;
    let solo = PostToolPipeline::run(&request(&standalone), &config, None);
    assert_eq!(
        solo.response.applied_operations,
        [AppliedOperation::Toon],
        "precondition: the standalone body routes to TOON"
    );
    let input = format!("```json\n{body}\n```\n");
    let run = PostToolPipeline::run(&request(&input), &config, None);
    assert_eq!(run.response.disposition, Disposition::Applied);
    assert_eq!(run.response.applied_operations, [AppliedOperation::Toon]);
    let output = &run.response.output;
    assert!(output.starts_with("```toon\n"), "{output}");
    assert!(output.ends_with("\n```\n"), "{output}");
    // The original fence label is gone from the transformed block.
    assert!(!output.contains("```json"));
}

#[test]
fn bare_json_document_inside_prose_is_a_region() {
    let body = mixed_json_region(60);
    let input = format!("HEAD /api/items HTTP/1.1\n\n{body}\n\n-- end of response --\n");
    assert_eq!(detect(&input), ContentType::PlainText);
    let found = mixed::regions(&input);
    assert_eq!(found.len(), 1);
    assert_eq!(found[0], (&body[..], mixed::RegionKind::Json));
    let run = PostToolPipeline::run(&request(&input), &mixed_config(), None);
    assert_eq!(run.response.disposition, Disposition::Applied);
    let output = &run.response.output;
    assert!(output.starts_with("HEAD /api/items HTTP/1.1\n\n"));
    assert!(output.ends_with("\n\n-- end of response --\n"));
}

#[test]
fn mixed_regions_inside_source_code_stay_verbatim() {
    let body = mixed_json_region(22);
    let report = format!("Records follow.\n{body}\nEnd of report.\n");
    let sources = [
        format!("#!/usr/bin/env python3\nrecords = (\n{body}\n)\n"),
        format!(
            "import os\nimport sys\nimport json\nimport csv\nimport re\n\
             text = '''\n```json\n{body}\n```\n'''\n"
        ),
        format!("from typing import Any\nfrom pathlib import Path\nimport json\n{body}\n"),
        format!("import json as js\nfrom os import path\nimport sys\nrecords = (\n{body}\n)\n"),
        format!(
            "from pathlib import Path as P\nimport re\nimport json  # data\n\
             records = \"\"\"\n{body}\n\"\"\"\n"
        ),
    ];
    for toon in [false, true] {
        let mut config = mixed_config();
        config.allow_toon = toon;
        config.min_toon_chars = 0;
        for origin in [ContentOrigin::CommandOutput, ContentOrigin::FileRead] {
            let run = |text: &str| {
                let mut req = request(text);
                req.content_origin = origin;
                // Match a host that cannot retrieve an earlier result.
                req.capabilities.recovery = tokenless_protocol::RecoveryMethod::None;
                PostToolPipeline::run(&req, &config, None)
            };
            let expected = if toon {
                AppliedOperation::Toon
            } else {
                AppliedOperation::JsonCleanup
            };
            let control = run(&report).response;
            assert_eq!(control.disposition, Disposition::Applied);
            assert_eq!(control.applied_operations, [expected]);

            for source in &sources {
                assert_eq!(detect(source), ContentType::SourceCode);
                assert!(mixed::has_recognizable_regions(source));
                let result = run(source);
                assert_eq!(result.response.disposition, Disposition::Passthrough);
                assert_eq!(result.response.content_type, Some(ContentType::SourceCode));
                assert_eq!(&result.response.output, source);
                assert!(result.response.applied_operations.is_empty());
                assert!(result.candidate.is_none());
            }
        }
    }
}

#[test]
fn mixed_report_preserves_a_fenced_program_and_compresses_separate_data() {
    let example =
        "# Notes\n\n```python\nimport os\nimport sys\nimport csv\nimport json\nimport re\n```\n\n";
    let data = mixed_json_region(22);
    let report = format!("{example}Inventory:\n```json\n{data}\n```\n");
    let result = PostToolPipeline::run(&request(&report), &mixed_config(), None).response;
    assert_eq!(result.content_type, Some(ContentType::PlainText));
    assert_eq!(result.disposition, Disposition::Applied);
    assert_eq!(result.applied_operations, [AppliedOperation::JsonCleanup]);
    assert!(result.output.starts_with(example));
}

#[test]
fn json_and_tabular_regions_coexist_in_one_result() {
    let body = mixed_json_region(30);
    let table = mixed_tabular_region(40);
    let input = format!("part 1\n\n{body}\n\npart 2\n\n```csv\n{table}\n```\n\nend\n");
    assert!(
        input.lines().count() <= MAX_SCAN_LINES,
        "both regions must be inside the recognition window",
    );
    let run = PostToolPipeline::run(&request(&input), &mixed_config(), None);
    assert_eq!(run.response.disposition, Disposition::Applied);
    let operations = &run.response.applied_operations;
    assert!(operations.contains(&AppliedOperation::JsonCleanup));
    assert!(operations.contains(&AppliedOperation::TabularCompaction));
    let output = &run.response.output;
    assert!(output.starts_with("part 1\n\n"));
    assert!(output.contains("part 2\n\n"));
    assert!(output.ends_with("\n\nend\n"));
}

#[test]
fn mixed_json_regions_follow_embedded_html_policy() {
    let body = embedded_document();
    let input = format!("before\n{body}\nafter\n");
    for (origin, enabled) in [
        (ContentOrigin::CommandOutput, true),
        (ContentOrigin::ApiResponse, true),
        (ContentOrigin::FileRead, true),
        (ContentOrigin::CommandOutput, false),
    ] {
        let mut config = mixed_config();
        config.html_extraction_enabled = enabled;
        let mut req = request(&input);
        req.content_origin = origin;
        let concrete = Arc::new(CountingStore::default());
        let store: Arc<dyn StashStore> = concrete.clone();
        let run = PostToolPipeline::run(&req, &config, Some(&store));
        if enabled && origin != ContentOrigin::FileRead {
            assert_eq!(run.response.disposition, Disposition::Applied);
            assert_eq!(
                run.response.applied_operations,
                [AppliedOperation::HtmlExtraction]
            );
            assert!(run.response.output.starts_with("before\n"));
            assert!(run.response.output.ends_with("\nafter\n"));
            assert_eq!(run.response.stash_keys.len(), 2);
            for key in &run.response.stash_keys {
                let payload = concrete.retrieve(key).unwrap().unwrap();
                assert!([rich_text("record"), rich_text("item")].contains(&payload));
            }
        } else {
            assert_eq!(run.response.output, input);
            assert!(run.response.applied_operations.is_empty());
            assert_eq!(concrete.len(), 0);
        }
    }
}

#[test]
fn malformed_and_unsupported_regions_stay_byte_for_byte() {
    let broken = "{\n  \"a\": 1,\n  \"b\": \n"; // unbalanced
    let python = "```python\nprint({\"not\": \"json\"})\n```\n";
    let table = mixed_tabular_region(40);
    // The table sits before the unbalanced opener: like an unclosed fence,
    // a bare document that never balances protects its remainder rather
    // than letting recognition carve regions out of an unterminated one.
    let input = format!("start\n\n```csv\n{table}\n```\n\n{broken}\n\n{python}\n");
    let run = PostToolPipeline::run(&request(&input), &mixed_config(), None);
    assert_eq!(run.response.disposition, Disposition::Applied);
    assert_eq!(
        run.response.applied_operations,
        [AppliedOperation::TabularCompaction]
    );
    let output = &run.response.output;
    assert!(output.contains(broken), "malformed JSON preserved");
    assert!(output.contains(python), "unsupported fence preserved");
}

#[test]
fn html_text_bodies_keep_their_original_bytes_in_a_fragment() {
    let json = record_array(16);
    let mut config = mixed_config();
    config.allow_toon = true;
    config.min_toon_chars = 0;
    let concrete = Arc::new(CountingStore::default());
    let store: Arc<dyn StashStore> = concrete.clone();
    for input in [
        format!("Excerpt <div data-products='\n{json}\n' hidden>Details</div>"),
        format!("Excerpt <button @click=\"show\" data-products='\n{json}\n'>Show</button>"),
        format!("<script type=\"application/ld+json\">\n {json}\n</script>"),
        format!(
            "<!-- preview -->\n<html><script\n data-example='> </script>'>\n{json}\n</SCRIPT >"
        ),
        format!("[excerpt] <script>\n</scripture>\n{json}\n"),
        format!("Report\n<style>\n/*\n{json}\n*/\n</style>"),
        format!("Embed <IFRAME src='about:blank'>\n{json}\n</iframe>"),
        format!("Fallback <noembed>\n{json}\n</noembed>"),
        format!("Fallback <noframes>\n{json}\n</noframes>"),
        format!("Excerpt <x-商品 data-products='\n{json}\n'></x-商品>"),
        format!("Field <textarea>\r\n~~~json\r\n{json}\r\n~~~\r\n</textarea>"),
        format!("Document <title>\n{json}\n</title>"),
        format!("Fallback <NoScript>\n{json}\n</NOSCRIPT>"),
        format!("Archive <xmp data-note='>'>\n{json}\n</xmp>"),
        format!("Literal <plaintext>\n</plaintext>\n{json}\n"),
    ] {
        assert_eq!(detect(&input), ContentType::PlainText);
        let run = PostToolPipeline::run(&request(&input), &config, Some(&store));
        assert_eq!(run.response.disposition, Disposition::Passthrough);
        assert_eq!(run.response.output, input);
        assert!(run.response.applied_operations.is_empty());
    }
    assert_eq!(concrete.stash_calls.load(Ordering::Relaxed), 0);
}

#[test]
fn html_text_bodies_do_not_hide_independent_regions() {
    let before = mixed_json_region(12);
    let after = mixed_json_region(14);
    let fragment = format!(
        "Excerpt <script></script><ScRiPt type=\"application/json\">\n{}\n</script>",
        mixed_json_region(10)
    );
    let input = format!("Before\n{before}\n{fragment}\nAfter\n{after}\nEnd");
    let run = PostToolPipeline::run(&request(&input), &mixed_config(), None);
    assert_eq!(run.response.disposition, Disposition::Applied);
    assert!(run.response.output.contains(&fragment));
    assert!(!run.response.output.contains(&before));
    assert!(!run.response.output.contains(&after));

    // Tag-like text in an explicit block or JSON string is data.
    let control = "~~~html\n<script>\n~~~\n<scripture>\n{\"tag\":\"<style>\"}\n[1]";
    assert_eq!(
        mixed::regions(control),
        [
            (r#"{"tag":"<style>"}"#, mixed::RegionKind::Json),
            ("[1]", mixed::RegionKind::Json),
        ]
    );
}

#[test]
fn html_text_bodies_ignore_apparent_tags_inside_comments_and_cdata() {
    for block in [
        "<iframe>\n<script>\n[0]\n</IFRAME>",
        "<noembed>\n[0]\n</noembed><noframes>\n[0]\n</noframes>",
        "<!-- <script> -->",
        "<!--\r\n<script>\r\n[0]\r\n-->",
        "<![CDATA[ <style> ]]>",
        "<!-- <title> --><![CDATA[\n[0]\n]]><script>\n[1]\n</script>",
        "<!--\n<script>\n--><textarea>\n[0]\n</textarea>",
        "<xMp>\n[0]\n</XMP><noscript>\n[1]\n</noscript>",
    ] {
        let input = format!("[2]\n{block}\n[3]\n");
        assert_eq!(
            mixed::regions(&input),
            [
                ("[2]", mixed::RegionKind::Json),
                ("[3]", mixed::RegionKind::Json)
            ],
            "{block:?}"
        );
    }
}

#[test]
fn html_text_bodies_protect_unclosed_spans_and_plaintext_to_the_end() {
    for opener in ["<!--", "<![CDATA[", "<xmp>", "<plaintext></plaintext>"] {
        let input = format!("[1]\n{opener}\n[2]\n");
        assert_eq!(mixed::regions(&input), [("[1]", mixed::RegionKind::Json)]);
    }
    for tag in ["<plaintext-id>", "<xmp2>", "<noscripture>", "<iframe-card>"] {
        let input = format!("{tag}\n[1]\n");
        assert_eq!(mixed::regions(&input), [("[1]", mixed::RegionKind::Json)]);
    }
}

#[test]
fn html_text_bodies_protect_quoted_attributes_without_hiding_later_data() {
    for tag in [
        "<div id=stock data-stock='\n[0]\n' hidden>",
        "<x-café title='<script>' data-stock='\n[0]\n'>",
        "<x-商品 data-stock='\n[0]\n'>",
        "<product-list\r\n data-x =\r\n '\r\n[0]\r\n'>",
        "<aside title='a > b' data-rows=\"\n[0]\n\">",
        "<a title='<script>'>help</a>",
        "<button [hidden]='busy' title='<script>'>Details</button>",
        "<section #default data-分类='旅行' data-stock='\n[0]\n'>",
        "<input (change)=\"show\" data-stock='\r\n[0]\r\n'>",
        "<div hidden><button @click='show' data-stock='\n[0]\n'>",
        "<p title=\"<!--\"><script>\n[0]\n</script>",
        "<span title='<plaintext>' data-kind='<![CDATA['>",
        "if size<limit then log",
        "Vec<T> with values",
    ] {
        let input = format!("[1]\nExcerpt {tag}\n[2]\n");
        assert_eq!(
            mixed::regions(&input),
            [
                ("[1]", mixed::RegionKind::Json),
                ("[2]", mixed::RegionKind::Json)
            ],
            "{tag:?}"
        );
    }
    assert!(mixed::regions("<p data-json='\n[0]\n").is_empty());
}

#[test]
fn html_text_bodies_count_toward_the_scan_limits() {
    // The first region starts on the last eligible physical line.
    let block = format!("<script>\n{}</script>\n", "x\n".repeat(MAX_SCAN_LINES - 3));
    assert_eq!(
        mixed::regions(&format!("{block}[1]\n[2]\n")),
        [("[1]", mixed::RegionKind::Json)]
    );
    // The byte window ends inside a multibyte character before the close.
    let long = format!(
        "<style>\n[1]\n{}\n</style>\n[2]",
        "界".repeat(MAX_SCAN_BYTES / 3)
    );
    assert!(mixed::regions(&long).is_empty());
}

#[test]
fn protected_code_blocks_are_never_extracted_from() {
    // A ```json fence that contains a fenced csv block: the outer block is
    // one region whose body is not valid JSON — nothing inside it may be
    // recognized, and the block must survive byte-for-byte.
    let nested = "```json\n{\n  \"snippet\": \"```csv\\na,b\\n1,2\\n```\",\n  \"n\": 1\n}\n```";
    let input = format!("before\n\n{nested}\n\nafter\n");
    let run = PostToolPipeline::run(&request(&input), &mixed_config(), None);
    // The body is valid JSON; whether it compresses depends on savings, but
    // no csv region may be carved out of it.
    if run.response.disposition == Disposition::Applied {
        assert_eq!(
            run.response.applied_operations,
            [AppliedOperation::JsonCleanup]
        );
    }
    assert!(run.response.output.contains("before\n\n"));
    assert!(run.response.output.contains("\n\nafter\n"));
}

#[test]
fn unclosed_fence_protects_the_rest_of_the_output() {
    let body = mixed_json_region(60);
    let input = format!("```json\n{{\"open\": 1\n\n{body}\n");
    assert_eq!(detect(&input), ContentType::PlainText);
    let found = mixed::regions(&input);
    assert!(found.is_empty(), "unclosed fence hides the document");
    let run = PostToolPipeline::run(&request(&input), &mixed_config(), None);
    assert_eq!(run.response.disposition, Disposition::Passthrough);
    assert_eq!(run.response.output, input);
}

#[test]
fn unknown_fence_labels_protect_their_block() {
    let table = mixed_tabular_region(40);
    let input = format!("```rust\nlet x = 1;\n{table}\n```\n\n```csv\n{table}\n```\n");
    let found = mixed::regions(&input);
    assert_eq!(found.len(), 1, "only the fenced csv after the rust block");
    assert_eq!(found[0].1, mixed::RegionKind::Tabular);
    assert_eq!(found[0].0, &table[..]);
    let run = PostToolPipeline::run(&request(&input), &mixed_config(), None);
    // The rust block is preserved verbatim.
    assert!(run.response.output.contains("```rust\nlet x = 1;\n"));
}

#[test]
fn whole_content_routes_take_precedence_over_mixed() {
    // Standalone JSON must keep its existing route even with mixed enabled.
    let input = mixed_json_region(60);
    let run = PostToolPipeline::run(&request(&input), &mixed_config(), None);
    assert_eq!(run.response.content_type, Some(ContentType::Json));
    // Standalone tabular likewise.
    let table = mixed_tabular_region(40);
    let run = PostToolPipeline::run(&request(&table), &mixed_config(), None);
    assert_eq!(run.response.content_type, Some(ContentType::Tabular));
}

#[test]
fn mixed_route_respects_the_switch() {
    let table = mixed_tabular_region(40);
    let input = format!("prose\n\n```csv\n{table}\n```\n\nprose\n");
    let mut config = mixed_config();
    config.mixed_content_enabled = false;
    let run = PostToolPipeline::run(&request(&input), &config, None);
    assert_eq!(run.response.disposition, Disposition::Passthrough);
    assert_eq!(run.response.output, input);
}

fn assert_mixed_preserves_command_result(
    input: &str,
    kind: ContentType,
    origin: ContentOrigin,
    config: &PostToolPipelineConfig,
) {
    assert_eq!(detect(input), kind);
    let mut req = request(input);
    req.content_origin = origin;
    let concrete = Arc::new(CountingStore::default());
    let store: Arc<dyn StashStore> = concrete.clone();
    let run = PostToolPipeline::run(&req, config, Some(&store));
    assert_eq!(run.response.content_type, Some(kind));
    assert_eq!(run.response.disposition, Disposition::Passthrough);
    assert_eq!(run.response.output, input);
    assert!(run.response.applied_operations.is_empty());
    assert!(run.response.stash_keys.is_empty());
    assert_eq!(concrete.stash_calls.load(Ordering::Relaxed), 0);
}

#[test]
fn mixed_regions_preserve_diff_context_when_the_diff_route_is_unavailable() {
    let json = record_array(16);
    // A context line starts with one space and can look like bare JSON.
    let patch =
        format!("diff --git a/f b/f\n--- a/f\n+++ b/f\n@@ -1,2 +1,2 @@\n-old\n+new\n {json}\n");
    let mut config = mixed_config();
    config.allow_toon = true;
    config.min_toon_chars = 0;
    config.diff_compression_enabled = false;
    for origin in [ContentOrigin::CommandOutput, ContentOrigin::FileRead] {
        assert_mixed_preserves_command_result(&patch, ContentType::Diff, origin, &config);
    }
    config.diff_compression_enabled = true;
    assert_mixed_preserves_command_result(
        &patch,
        ContentType::Diff,
        ContentOrigin::ApiResponse,
        &config,
    );

    let report = format!("Inventory\n {json}\n");
    let run = PostToolPipeline::run(&request(&report), &config, None);
    assert_eq!(run.response.disposition, Disposition::Applied);
    assert_ne!(run.response.output, report);
}

#[test]
fn mixed_regions_preserve_ineligible_api_logs_and_search_hits() {
    let mut config = mixed_config();
    config.search_path_sharing_enabled = false;
    config.allow_toon = true;
    config.min_toon_chars = 0;
    for (prefix, kind) in [
        (build_log(), ContentType::BuildLog),
        (search_input(), ContentType::SearchResults),
    ] {
        let input = format!("{prefix}{}\n", record_array(16));
        assert_mixed_preserves_command_result(&input, kind, ContentOrigin::ApiResponse, &config);
    }
}

#[test]
fn grep_outputs_never_enter_the_mixed_route() {
    let table = mixed_tabular_region(40);
    let input = format!("prose\n\n```csv\n{table}\n```\n\nprose\n");
    let mut req = request(&input);
    req.tool_name = "Grep".into();
    // The search-output-protection gate claims Grep results for the search
    // route before mixed could ever see them; for csv prose the search
    // compressor offers nothing, so the run ends in the same no-savings
    // verdict the search route itself issues for untouched output.
    let run = PostToolPipeline::run(&req, &mixed_config(), None);
    assert_eq!(run.response.disposition, Disposition::NoSavings);
    assert_eq!(run.response.output, input);
    // With search path sharing off, the gate drops and Grep output falls
    // through every route untouched.
    let mut config = mixed_config();
    config.search_path_sharing_enabled = false;
    let run = PostToolPipeline::run(&req, &config, None);
    assert_eq!(run.response.disposition, Disposition::Passthrough);
    assert_eq!(run.response.output, input);
}

#[test]
fn no_savings_reconstructs_the_original() {
    // An already-compact table offers compaction nothing: every region is
    // preserved, no candidate exists, and the original output is kept.
    let rows = (0..40)
        .map(|i| format!("{i},v{i}"))
        .collect::<Vec<_>>()
        .join("\n");
    let input = format!("prose before\n\n```csv\n{rows}\n```\n\nprose after\n");
    let run = PostToolPipeline::run(&request(&input), &mixed_config(), None);
    assert_eq!(run.response.disposition, Disposition::Passthrough);
    assert_eq!(run.response.output, input);
}

#[test]
fn an_unchanged_json_region_rolls_back_its_tentative_stash_writes() {
    // A compact numeric array the record-sampling flow cannot shrink: the
    // bounded session still stashes its dropped-tail candidate before the
    // savings gate rejects it — the recovery marker is far longer than the
    // dropped tail, so the selected candidate equals the region — while the
    // tentative Stash write has already reached the store. The run must
    // route those writes through the ledger so the reject path rolls them
    // back; dropping them with the rejected outcome would leak an
    // unreferenced Stash row into the store.
    let body = serde_json::to_string(&(0..40).map(|_i| 0).collect::<Vec<_>>()).unwrap();
    let input = format!("before\n{body}\nafter\n");
    let config = mixed_config();
    // Precondition: the standalone route also reports no savings for this
    // body, so the mixed region's outcome really is an unchanged one.
    let solo = PostToolPipeline::run(&request(&body), &config, None);
    assert_eq!(solo.response.disposition, Disposition::NoSavings);
    let concrete = Arc::new(CountingStore::default());
    let store: Arc<dyn StashStore> = concrete.clone();
    let run = PostToolPipeline::run(&request(&input), &config, Some(&store));
    // A recognized region that produced only tentative writes is a tried
    // and rejected candidate, not untouched content: the same no-savings
    // verdict the standalone JSON route issues for an unchanged body.
    assert_eq!(run.response.disposition, Disposition::NoSavings);
    assert_eq!(run.response.output, input);
    assert_eq!(run.response.applied_operations, []);
    assert_eq!(run.response.stash_keys, Vec::<String>::new());
    // Nothing persists: the ledger owned the tentative write and rolled it
    // back when the run rejected the operation-free candidate.
    assert_eq!(concrete.len(), 0);
}

#[test]
fn a_failing_region_write_surfaces_as_a_stash_error_not_passthrough() {
    // An unchanged region whose only Stash write fails must not degrade to
    // an ordinary passthrough: the standalone array route reports
    // `{count} stash write operation(s) failed` for the same body and the
    // same fault, and the wrapped mixed run reports the same error count.
    // The original text is preserved either way; the defect would be the
    // silent success.
    let body = serde_json::to_string(&(0..40).map(|_i| 0).collect::<Vec<_>>()).unwrap();
    let input = format!("before\n{body}\nafter\n");
    let config = mixed_config();
    // Precondition: the standalone route surfaces the storage failure.
    let solo_store = Arc::new(CountingStore {
        // Pre-advance the counter so the very first `stash` call fails, the
        // same trick the diff route's fault-injection test uses.
        stash_calls: AtomicUsize::new(1),
        fail_stashes_after: 1,
        ..CountingStore::default()
    });
    let store: Arc<dyn StashStore> = solo_store.clone();
    let solo = PostToolPipeline::run(&request(&body), &config, Some(&store));
    assert!(
        solo.stash_errors.is_some_and(|count| count > 0),
        "precondition: standalone route reports the stash failure",
    );
    // The wrapped run must too.
    let mixed_store = Arc::new(CountingStore {
        stash_calls: AtomicUsize::new(1),
        fail_stashes_after: 1,
        ..CountingStore::default()
    });
    let store: Arc<dyn StashStore> = mixed_store.clone();
    let run = PostToolPipeline::run(&request(&input), &config, Some(&store));
    // The failed write leaves a zero-operation candidate, which the arbiter
    // reads as no-savings — the same disposition the diff and build-log
    // routes issue under an injected stash fault. The output is unchanged
    // either way; the defect this pins is the error count, not the verdict.
    assert_eq!(run.response.disposition, Disposition::NoSavings);
    assert_eq!(run.response.output, input);
    assert_eq!(run.stash_errors, Some(1));
    assert_eq!(run.stash_writes, Some(0));
    assert_eq!(mixed_store.len(), 0);
}

#[test]
fn a_bare_table_without_boundaries_never_enters_the_route() {
    let table = mixed_tabular_region(40);
    let input = format!("prose before\n\n{table}\r\n\r\nprose after\n");
    let run = PostToolPipeline::run(&request(&input), &mixed_config(), None);
    assert_eq!(run.response.disposition, Disposition::Passthrough);
    assert_eq!(run.response.output, input);
}

#[test]
fn timeout_keeps_the_original_output() {
    let table = mixed_tabular_region(40);
    let input = format!("prose\n\n```csv\n{table}\n```\n\nprose\n");
    let mut config = mixed_config();
    config.timeout = Duration::ZERO;
    let run = PostToolPipeline::run(&request(&input), &config, None);
    assert_eq!(run.response.output, input);
    assert_ne!(run.response.disposition, Disposition::Applied);
}

#[test]
fn truncated_json_region_reports_recoverability_and_stash() {
    // Mirror of the standalone truncation fixture: an object wrapping a
    // string array far past the head budget, so the bounded flow — not the
    // record-sampling flow, which only applies to arrays of objects —
    // produces the truncation.
    let body = serde_json::to_string(&serde_json::json!({
        "report": "diagnostic context",
        "items": (0..100)
            .map(|index| format!("item-{index}-{}", "x".repeat(80)))
            .collect::<Vec<_>>(),
    }))
    .unwrap();
    let input = format!("report\n\n{body}\n\nend\n");
    let mut config = mixed_config();
    config.json.truncate_arrays_at = 4;
    config.json.array_tail_preserve = 0;
    config.require_reversibility = false;
    let concrete = Arc::new(CountingStore::default());
    let store: Arc<dyn StashStore> = concrete.clone();
    let run = PostToolPipeline::run(&request(&input), &config, Some(&store));
    assert_eq!(run.response.disposition, Disposition::Applied);
    assert!(
        run.response
            .applied_operations
            .contains(&AppliedOperation::JsonTruncation)
    );
    assert_eq!(run.response.stash_keys.len(), 1);
    assert!(!run.response.output.is_empty());
    // Same metric attribution as the standalone JSON route: whatever the
    // region's truncation produced, the mixed run reports exactly what the
    // standalone run reports for the same body under the same config —
    // not a hardcoded None.
    let solo = PostToolPipeline::run(&request(&body), &config, Some(&store));
    assert_eq!(
        solo.unrecoverable_truncations,
        run.unrecoverable_truncations
    );
    assert!(run.unrecoverable_truncations.is_some());
}

#[test]
fn out_of_window_tail_survives_byte_for_byte_through_the_pipeline() {
    // The recognition tests at the byte/line bounds only pin recognition.
    // This pins the applied end-to-end contract: a region inside the scan
    // window compresses while prose before it, prose between the fence and
    // the window cut, and the tail beyond the cut all survive verbatim.
    let body = mixed_json_region(60);
    let head = "prose head\n\n";
    let tail = "y".repeat(MAX_SCAN_BYTES - head.len() - 100) + "\n\nout-of-window tail\n";
    let input = format!("{head}```json\n{body}\n```\n{tail}");
    assert_eq!(detect(&input), ContentType::PlainText);
    assert!(
        input.len() > MAX_SCAN_BYTES,
        "precondition: tail crosses the byte bound"
    );
    let run = PostToolPipeline::run(&request(&input), &mixed_config(), None);
    assert_eq!(run.response.disposition, Disposition::Applied);
    assert_eq!(
        run.response.applied_operations,
        [AppliedOperation::JsonCleanup]
    );
    let output = &run.response.output;
    assert!(output.starts_with(&format!("{head}```json\n")), "{output}");
    assert!(output.ends_with(&tail), "{output}");
}

#[test]
fn markdown_table_with_inline_backticks_keeps_json_looking_cell_unchanged() {
    let padded_ones = format!("[{}                1]", "                1,".repeat(19));
    let input =
        format!("| a | b |\n|---|---|\n| 1 | 2 |\n```label``` | details\n{padded_ones} | x | y\n");

    let run = PostToolPipeline::run(&request(&input), &mixed_config(), None);
    assert_eq!(run.response.output, input);
    assert_eq!(run.response.content_type, Some(ContentType::Tabular));
    assert!(run.response.applied_operations.is_empty());
}

#[test]
fn markdown_table_followed_by_fenced_json_keeps_mixed_compression() {
    let body = mixed_json_region(40);
    let input = format!("| col | val |\n|---|---|\n| a | 1 |\n\n```json\n{body}\n```\n");
    assert_ne!(detect(&input), ContentType::Tabular);
    let run = PostToolPipeline::run(&request(&input), &mixed_config(), None);
    assert_eq!(run.response.disposition, Disposition::Applied);
    assert_eq!(
        run.response.applied_operations,
        [
            AppliedOperation::TabularCompaction,
            AppliedOperation::JsonCleanup
        ]
    );
    assert!(
        run.response
            .output
            .starts_with("|col|val|\n|---|---|\n|a|1|\n\n```json\n")
    );
    assert!(run.response.after_tokens < run.response.before_tokens);
}

#[test]
fn tab_padded_markdown_table_followed_by_fenced_json_keeps_mixed_compression() {
    let body = mixed_json_region(40);
    let mut table = String::from("| a\t| b |\n|---\t|---|\n");
    for _ in 0..8 {
        table.push_str("| 1\t| 2 |\n");
    }
    let input = format!("{table}\n```json\n{body}\n```\n");
    assert_ne!(detect(&input), ContentType::Tabular);
    let run = PostToolPipeline::run(&request(&input), &mixed_config(), None);
    assert_eq!(run.response.disposition, Disposition::Applied);
    assert_eq!(
        run.response.applied_operations,
        [AppliedOperation::JsonCleanup]
    );
    assert!(run.response.output.starts_with(&table));
    assert!(run.response.after_tokens < run.response.before_tokens);
}

#[test]
fn tab_padded_one_column_gfm_table_followed_by_fenced_json_keeps_mixed_compression() {
    let body = mixed_json_region(40);
    for (header, delim, row) in [
        ("| a |\t\n", ":---:\t\n", "| x |\t\n"),
        ("a\t\n", "|:---:|\t\n", "| x |\t\n"),
        ("Summary\t\n", ":---:\t\n", "x\t\n"),
    ] {
        let mut table = String::from(header);
        table.push_str(delim);
        for _ in 0..8 {
            table.push_str(row);
        }
        let input = format!("{table}\n```json\n{body}\n```\n");
        assert_eq!(
            detect(&input),
            ContentType::PlainText,
            "one-column tab-padded GFM + fence must not route to Tabular: {header:?} / {delim:?}"
        );
        let run = PostToolPipeline::run(&request(&input), &mixed_config(), None);
        assert_eq!(run.response.content_type, Some(ContentType::PlainText));
        assert_eq!(run.response.disposition, Disposition::Applied);
        assert_eq!(
            run.response.applied_operations,
            [AppliedOperation::JsonCleanup]
        );
        assert!(run.response.output.starts_with(&table));
        assert!(run.response.after_tokens < run.response.before_tokens);
    }

    // Rectangular TSV control with colon/pipe-like cells stays on the Tabular route.
    let mut rect_tsv = String::from("name\tmarker\r\nalice\t:---:\r\nbob\t|:---:|\r\n");
    for i in 0..8 {
        rect_tsv.push_str(&format!("u{i}\tv{i}\r\n"));
    }
    assert_eq!(detect(&rect_tsv), ContentType::Tabular);
    let run = PostToolPipeline::run(&request(&rect_tsv), &mixed_config(), None);
    assert_eq!(run.response.content_type, Some(ContentType::Tabular));
    assert!(
        !run.response
            .applied_operations
            .contains(&AppliedOperation::JsonCleanup)
    );
    assert_eq!(
        parse_delimited_cells(&run.response.output, '\t'),
        parse_delimited_cells(&rect_tsv, '\t')
    );
}

fn parse_delimited_cells(input: &str, delimiter: char) -> Vec<Vec<String>> {
    let mut rows = Vec::new();
    let mut row = Vec::new();
    let mut field = String::new();
    let mut chars = input.chars().peekable();
    let mut in_quotes = false;
    let mut started = false;

    while let Some(ch) = chars.next() {
        if in_quotes {
            if ch == '"' {
                if chars.peek() == Some(&'"') {
                    chars.next();
                    field.push('"');
                } else {
                    in_quotes = false;
                }
            } else {
                field.push(ch);
            }
            continue;
        }
        match ch {
            '"' if field.is_empty() => {
                in_quotes = true;
                started = true;
            }
            c if c == delimiter => {
                row.push(std::mem::take(&mut field));
                started = true;
            }
            '\r' => {
                if chars.peek() == Some(&'\n') {
                    chars.next();
                }
                if started || !row.is_empty() {
                    row.push(std::mem::take(&mut field));
                    rows.push(std::mem::take(&mut row));
                    started = false;
                }
            }
            '\n' => {
                if started || !row.is_empty() {
                    row.push(std::mem::take(&mut field));
                    rows.push(std::mem::take(&mut row));
                    started = false;
                }
            }
            c => {
                field.push(c);
                started = true;
            }
        }
    }
    if started || !row.is_empty() {
        row.push(field);
        rows.push(row);
    }
    rows
}

#[test]
fn quoted_multiline_csv_with_markdown_separator_and_json_stays_tabular() {
    let padded_ones = format!("[\n{}\n  1\n]", "                1,\n".repeat(20));
    for record_count in [3usize, 12usize] {
        let mut rows = String::from("id,note\r\n");
        rows.push_str(&format!(
            "1,\"intro | note\r\n|---|---|\r\n```json\r\n{padded_ones}\r\n```\r\nend\"\r\n"
        ));
        for i in 2..=record_count {
            rows.push_str(&format!("{i},short\r\n"));
        }
        assert_eq!(detect(&rows), ContentType::Tabular);
        let run = PostToolPipeline::run(&request(&rows), &mixed_config(), None);
        assert_eq!(run.response.content_type, Some(ContentType::Tabular));
        assert!(
            !run.response
                .applied_operations
                .contains(&AppliedOperation::JsonCleanup)
        );
        assert_eq!(
            parse_delimited_cells(&run.response.output, ','),
            parse_delimited_cells(&rows, ','),
            "CSV cells must remain equivalent after tabular routing (records={record_count})"
        );
    }
}

#[test]
fn valid_tsv_with_pipe_and_separator_cells_stays_tabular_with_equal_cells() {
    let input = "name\tnotes\r\nalice\t|short\r\n---\t|---\r\nbob\tshort\r\n";
    assert_eq!(detect(input), ContentType::Tabular);
    let run = PostToolPipeline::run(&request(input), &mixed_config(), None);
    assert_eq!(run.response.content_type, Some(ContentType::Tabular));
    assert!(
        !run.response
            .applied_operations
            .contains(&AppliedOperation::JsonCleanup)
    );
    assert_eq!(
        parse_delimited_cells(&run.response.output, '\t'),
        parse_delimited_cells(input, '\t')
    );
}

#[test]
fn markdown_table_followed_by_html_block_routes_as_plain_text() {
    let input = "| a | b |\n|---|---|\n| 1 | 2 |\n<div>follow-up | notes</div>";
    assert_eq!(detect(input), ContentType::PlainText);
    let run = PostToolPipeline::run(&request(input), &mixed_config(), None);
    assert_eq!(run.response.content_type, Some(ContentType::PlainText));
}

#[test]
fn setext_headings_and_thematic_breaks_after_table_preserve_mixed_compression() {
    let padded_array = format!("[{}1]\n", "                1,".repeat(20));
    // Setext heading variants (colon-free `-` underlines).
    for header in [
        "Summary\n-------\n",
        "Summary\n---\n",
        "Summary\n--\n",
        "Summary\n-\n",
        "| a |\n---\n",
        "| a |\n--\n",
    ] {
        let input = format!("{header}{padded_array}");
        assert_eq!(detect(&input), ContentType::PlainText);
        let run = PostToolPipeline::run(&request(&input), &mixed_config(), None);
        assert_eq!(run.response.content_type, Some(ContentType::PlainText));
        assert!(
            run.response
                .applied_operations
                .contains(&AppliedOperation::JsonCleanup)
        );
    }

    // Thematic breaks after valid table: ---, ***, ___, _ _ _
    let table = "| a | b |\n|---|---|\n| 1 | 2 |\n";
    for sep in ["---", "***", "___", "_ _ _"] {
        let input = format!("{table}{sep}\n{padded_array}");
        assert_eq!(detect(&input), ContentType::PlainText);
        let run = PostToolPipeline::run(&request(&input), &mixed_config(), None);
        assert_eq!(run.response.content_type, Some(ContentType::PlainText));
        assert!(
            run.response
                .applied_operations
                .contains(&AppliedOperation::JsonCleanup)
        );
    }

    // Lone pipe after valid table leaves following array eligible for compression
    let lone_pipe_input = format!("{table}|\n{padded_array}");
    assert_eq!(detect(&lone_pipe_input), ContentType::PlainText);
    let run = PostToolPipeline::run(&request(&lone_pipe_input), &mixed_config(), None);
    assert_eq!(run.response.content_type, Some(ContentType::PlainText));
    assert!(
        run.response
            .applied_operations
            .contains(&AppliedOperation::JsonCleanup)
    );

    // Two-hyphen control stays tabular (does NOT route to mixed json cleanup)
    let two_hyphen_table = format!("{table}--\n");
    assert_eq!(detect(&two_hyphen_table), ContentType::Tabular);
    let run = PostToolPipeline::run(&request(&two_hyphen_table), &mixed_config(), None);
    assert_eq!(run.response.content_type, Some(ContentType::Tabular));
    assert!(
        !run.response
            .applied_operations
            .contains(&AppliedOperation::JsonCleanup)
    );
    assert_eq!(run.response.output, two_hyphen_table);
}

#[test]
fn standalone_gfm_table_shapes_stay_byte_identical() {
    let padded_array = format!("[{}1]\n", "                1,".repeat(20));
    let table = "| a | b |\n|---|---|\n| 1 | 2 |\n";

    // Standalone GFM tables with escaped-pipe body rows (example 200) or
    // one-column header/alignment delimiters (including pipe-free colon
    // delimiters) stay byte-for-byte on the Tabular route.
    for kept in [
        format!("{table}left \\| right\n{padded_array}"),
        format!("{table}| left \\| right |\n{padded_array}"),
        format!("| a |\n:---:\n{padded_array}"),
        format!("| a |\n|:---:|\n{padded_array}"),
        format!("a\n|:---:|\n{padded_array}"),
        format!("Summary\n:---:\n{padded_array}"),
        format!("Summary\n:---\n{padded_array}"),
        format!("Summary\n---:\n{padded_array}"),
        format!("Summary\n:-\n{padded_array}"),
        format!("left \\| right\n:---:\n{padded_array}"),
    ] {
        assert_eq!(detect(&kept), ContentType::Tabular, "{kept:?}");
        let run = PostToolPipeline::run(&request(&kept), &mixed_config(), None);
        assert_eq!(run.response.content_type, Some(ContentType::Tabular));
        assert!(
            !run.response
                .applied_operations
                .contains(&AppliedOperation::JsonCleanup)
        );
        assert_eq!(run.response.output, kept);
    }
}

#[test]
fn mixed_markdown_compacts_only_padding_and_preserves_json_boundaries() {
    let json = mixed_json_region(10);
    let compact_json =
        serde_json::to_string(&serde_json::from_str::<serde_json::Value>(&json).unwrap()).unwrap();
    for eol in ["\n", "\r\n"] {
        let before = format!(
            "| id     |       label        | state     |{eol}\
             | :------ | :---------: | -------: |{eol}\
             | 001    | [东  京](url)   | *ready*  |{eol}\
             | 001    | [东  京](url)   | *ready*  |{eol}\
             |    | a \\| b | \u{a0}3.40e+12\u{a0} |{eol}"
        );
        let after = format!(
            "|id|label|state|{eol}|:---|:---:|---:|{eol}\
             |001|[东  京](url)|*ready*|{eol}|001|[东  京](url)|*ready*|{eol}\
             ||a \\| b|\u{a0}3.40e+12\u{a0}|{eol}"
        );
        let wrap = |table: &str, data: &str| {
            format!("Report  {eol}{eol}{table}{eol}```json{eol}{data}{eol}```{eol}  end  ")
        };
        let input = wrap(&before, &json);
        let expected = wrap(&after, &compact_json);
        let store = Arc::new(CountingStore::default());
        let erased: Arc<dyn StashStore> = store.clone();
        let mut cfg = mixed_config();
        cfg.allow_toon = false;
        let run = PostToolPipeline::run(&request(&input), &cfg, Some(&erased));
        assert_eq!(
            run.response.applied_operations,
            [
                AppliedOperation::TabularCompaction,
                AppliedOperation::JsonCleanup
            ]
        );
        assert_eq!(run.response.output, expected);
        assert_eq!(run.response.recoverability, Recoverability::Lossless);
        assert!(run.response.stash_keys.is_empty());
        assert_eq!(store.stash_calls.load(Ordering::Relaxed), 0);
        assert_eq!(
            PostToolPipeline::run(&request(&expected), &cfg, None)
                .response
                .output,
            expected
        );
    }
}

#[test]
fn rejected_markdown_does_not_block_an_independent_json_fence() {
    let json = mixed_json_region(10);
    let table = "|     id     |     desc      |\n|:------|------:|\n| 01 | a  b |\n";
    for original in [
        "|a|b|\n|---|---|\n|1|2|\n".to_owned(),
        format!("{table}| ragged |"),
        format!("{table}| another | row | extra |"),
        format!("{table}continuation"),
        format!("{table}| text\\   | 2 |"),
        format!("{table}| text\\\\| 2 |"),
        format!("{table}| text | 2 \\|"),
        table.replace(":------", ":--"),
        table.replace("01", "0\t1"),
        format!("    {table}"),
        format!("Quote\n{table}"),
        format!("```text\n{table}\n```\n"),
        format!("<!--\n\n{table}\n\n-->\n"),
        format!("progress\r<!--\n\n{table}\n\n-->\n"),
        format!("{table}```json\n[1]\n```"),
    ] {
        let prefix = format!("Report\n\n{original}\n\n```json\n");
        let input = format!("{prefix}{json}\n```\n");
        let mut cfg = mixed_config();
        cfg.allow_toon = false;
        let run = PostToolPipeline::run(&request(&input), &cfg, None);
        assert_eq!(
            run.response.applied_operations,
            [AppliedOperation::JsonCleanup],
            "{original:?}"
        );
        assert!(run.response.output.starts_with(&prefix), "{original:?}");
    }
}

#[test]
fn mixed_markdown_requires_complete_boundaries_and_respects_the_opt_in() {
    let row = "|     00047     |     `x  y`    |\n";
    let wide = format!(
        "|     ID     |     name     |\n|----|----|\n{}",
        row.repeat(220)
    );
    let text = format!("Start\n\n{wide}\nEnd");
    let run = PostToolPipeline::run(&request(&text), &mixed_config(), None);
    assert_eq!(
        run.response.output,
        format!(
            "Start\n\n|ID|name|\n|---|---|\n{}\nEnd",
            "|00047|`x  y`|\n".repeat(220)
        )
    );
    assert_eq!(
        run.response.applied_operations,
        [AppliedOperation::TabularCompaction]
    );
    for unchanged in [
        text.replace("\n\nEnd", "\n|ragged|\n\nEnd"),
        // A bare CR opens a new Markdown line before this code fence.
        format!("progress\r```text\n\n{wide}\n```\n"),
        format!(
            "Start\n\n{wide}{}\nEnd",
            row.repeat(MAX_SCAN_BYTES / row.len())
        ),
        format!("{}{wide}\nEnd", "prose\n\n".repeat(MAX_SCAN_LINES / 2)),
    ] {
        let run = PostToolPipeline::run(&request(&unchanged), &mixed_config(), None);
        assert_eq!(run.response.output, unchanged);
    }
    let mut disabled = mixed_config();
    disabled.mixed_content_enabled = false;
    assert_eq!(
        PostToolPipeline::run(&request(&text), &disabled, None)
            .response
            .output,
        text
    );
    let mut protected = request(&text);
    protected.tool_name = "Grep".into();
    assert_eq!(
        PostToolPipeline::run(&protected, &mixed_config(), None)
            .response
            .output,
        text
    );
}

#[test]
fn mixed_markdown_bounds_progress_and_html_guards() {
    let table = "|        id      |    status      |\n|:------|-----:|\n|  01  |  ok  |\n";
    let compact = "|id|status|\n|:---|---:|\n|01|ok|\n";
    for (before, after) in [
        ("Report", "progress\rmore"),
        ("Downloading\r 45%", "End"),
        ("\x1b[2K\rInstalling... 45%\x1b[0m", "End"),
        ("Report\n\n```text\nprogress\rmore\n```", "End"),
        ("Report\n\n<6>systemd[1]: started", "End"),
        ("Report\n\n<!-- done -->", "End"),
        ("Report\n\n<div>done</div>", "End"),
    ] {
        let wrap = |body| format!("{before}\n\n{body}\n{after}");
        let run = PostToolPipeline::run(&request(&wrap(table)), &mixed_config(), None);
        assert_eq!(run.response.output, wrap(compact), "{before:?} {after:?}");
    }
    for before in [
        "progress\r~~~text",
        "progress\r<!--",
        "Report\n\n<PrE>",
        "Report\n\n<script>",
        "Report\n\n<style>",
        "Report\n\n<textarea>",
        "Report\n\n<?xml",
        "Report\n\n<![CDATA[",
        "Report\n\n<!-- unfinished",
        // A hidden close can turn the next visible fence into an opener.
        "Report\n\n```text\nprogress\r```\n```",
    ] {
        let input = format!("{before}\n\n{table}\nEnd");
        let run = PostToolPipeline::run(&request(&input), &mixed_config(), None);
        assert_eq!(run.response.output, input, "{before:?}");
    }
    let redraws = "progress\r".repeat(MAX_SCAN_LINES);
    let input = format!("{redraws}\n\n{table}\nEnd");
    let run = PostToolPipeline::run(&request(&input), &mixed_config(), None);
    assert_eq!(run.response.output, input);
}

#[test]
fn mixed_markdown_keeps_tables_hidden_by_a_bracketed_log() {
    let table = "|        id      |    status      |\n|:------|-----:|\n|  01  |  ok  |\n";
    // A balanced span can be ordinary log text. Its closing bracket
    // need not be outside the code or raw HTML it encloses.
    for (before, after) in [
        ("[worker\n```text\n]", "```"),
        ("{\n   ~~~\n}", "~~~"),
        ("[worker\n<pre>\n]", "</pre>"),
        ("[worker\n<!--\n]", "-->"),
    ] {
        let input = format!("Report\n\n{before}\n\n{table}\n{after}\n");
        let run = PostToolPipeline::run(&request(&input), &mixed_config(), None);
        assert_eq!(run.response.output, input, "{before:?}");
        assert!(run.response.applied_operations.is_empty());
    }
}

#[test]
fn mixed_markdown_requires_real_fence_and_paragraph_breaks() {
    let table = "|        id      |    status      |\n|:------|-----:|\n|  01  |  ok  |\n";
    for input in [
        format!("Report\n\n```text\n```\u{a0}\n\n{table}\n```\n"),
        format!("Report\n\n~~~text\n~~~\u{3000}\n\n{table}\n~~~\n"),
        format!("Report\n\x0c\n{table}\nEnd"),
        format!("Report\n\n{table}\x0c\nEnd"),
    ] {
        let run = PostToolPipeline::run(&request(&input), &mixed_config(), None);
        assert_eq!(run.response.output, input, "{input:?}");
    }
    let prefix = "Report\n\n[worker\n]\n```text\nsample\n``` \t\n\t\n";
    let input = format!("{prefix}{table}\t\nEnd");
    let run = PostToolPipeline::run(&request(&input), &mixed_config(), None);
    assert_eq!(
        run.response.output,
        format!("{prefix}|id|status|\n|:---|---:|\n|01|ok|\n\t\nEnd")
    );
}

#[test]
fn mixed_markdown_keeps_the_bom_outside_the_first_block() {
    let table = "|        id      |    status      |\n|:------|-----:|\n|  01  |  ok  |\n";
    for (open, close) in [
        ("~~~text", "~~~"),
        ("   ```text", "```"),
        ("<pre>", "</pre>"),
        ("<!--", "-->"),
    ] {
        let input = format!("\u{feff}{open}\nexample\n\n{table}\n{close}\n");
        let run = PostToolPipeline::run(&request(&input), &mixed_config(), None);
        assert_eq!(run.response.output, input, "{open:?}");
        assert!(run.response.applied_operations.is_empty());
    }

    // A real table after a closed block is still eligible. Preserve the
    // leading mark and every byte of the block in the reconstructed result.
    let before = "\u{feff}~~~text\nexample\n~~~\n\n";
    let input = format!("{before}{table}\nEnd");
    let run = PostToolPipeline::run(&request(&input), &mixed_config(), None);
    assert_eq!(
        run.response.output,
        format!("{before}|id|status|\n|:---|---:|\n|01|ok|\n\nEnd")
    );
}

#[test]
fn mixed_markdown_keeps_examples_after_list_fences() {
    let table = "|        id      |    status      |\n|:------|-----:|\n|  01  |  ok  |\n";
    for list in [
        "- ```text\n  log\n  ```",
        "1. ```text\n   log\n   ```",
        "- Example\n    ```text\n  log\n  ```",
        "progress 100%\r- Example\n    ```text\n  log\n  ```",
        "refresh\r\r1. Example\n   ~~~text\n   log\n\t~~~",
        "1. Example\n   ```text\n   log\n\t```",
    ] {
        let suffix = format!("\n{list}\n\n```\n\n{table}\n```\n");
        let input = format!("Report\n\n{table}{suffix}");
        let run = PostToolPipeline::run(&request(&input), &mixed_config(), None);
        assert_eq!(
            run.response.output,
            format!("Report\n\n|id|status|\n|:---|---:|\n|01|ok|\n{suffix}"),
            "{list:?}"
        );
    }
}

#[test]
fn mixed_markdown_keeps_real_tables_after_ordinary_lists() {
    let table = "|        id      |    status      |\n|:------|-----:|\n|  01  |  ok  |\n";
    for prefix in [
        "- one\n- two",
        "progress 100%\r- one\n- two",
        "1. one\n\n~~~text\nlog\n~~~",
        "    ~~~text\n    ~~~",
    ] {
        let input = format!("{prefix}\n\n{table}\nEnd");
        let run = PostToolPipeline::run(&request(&input), &mixed_config(), None);
        assert_eq!(
            run.response.output,
            format!("{prefix}\n\n|id|status|\n|:---|---:|\n|01|ok|\n\nEnd")
        );
    }
}

#[test]
fn mixed_markdown_preserves_table_literals_in_source() {
    let table = "|        id      |    status      |\n|:------|-----:|\n|  01  |  ok  |\n";
    let source = format!("#!/usr/bin/env python3\nDATA = \"\"\"\n\n{table}\n\"\"\"\n");
    for input in [source.clone(), source.replace('\n', "\r\n")] {
        assert_eq!(detect(&input), ContentType::SourceCode);
        let run = PostToolPipeline::run(&request(&input), &mixed_config(), None);
        assert_eq!(run.response.output, input);
        assert!(run.response.applied_operations.is_empty());
        assert!(run.response.stash_keys.is_empty());
    }

    let report = format!("Report\n\n{table}\nEnd");
    assert_eq!(detect(&report), ContentType::PlainText);
    let run = PostToolPipeline::run(&request(&report), &mixed_config(), None);
    assert_eq!(
        run.response.output,
        "Report\n\n|id|status|\n|:---|---:|\n|01|ok|\n\nEnd"
    );
}
