// Copyright 2026 Alibaba Cloud
//
// Licensed under the Apache License, Version 2.0 (the "License");
// you may not use this file except in compliance with the License.
// You may obtain a copy of the License at
//
//     http://www.apache.org/licenses/LICENSE-2.0
//
// Unless required by applicable law or agreed to in writing, software
// distributed under the License is distributed on an "AS IS" BASIS,
// WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
// See the License for the specific language governing permissions and
// limitations under the License.

//! Shared fixture generators for the tokenless benchmark suite.
//!
//! This crate currently covers **L1 — the component layer** of the
//! four-layer tokenless benchmark plan: every bench and test measures one
//! compressor (schema, response, TOON, RTK rewrite) in isolation, which is
//! why all bench/test targets carry the `l1_` prefix. Higher layers (L2
//! module-level comparison and beyond) land separately under their own
//! prefixes.
//!
//! Every benchmark and quality/adversarial test draws its inputs from here so
//! the same synthetic payloads back both the latency numbers and the
//! correctness assertions. Keeping generation deterministic (no RNG) makes
//! criterion runs comparable across machines and reruns.
//!
//! Search, path, tabular, build-log and HTML generators are shared, at differing sizes.
//! [`domains`] measures JSON on the canonical fixture; [`component_cases`] uses synthetic JSON.
//! Headline counts use o200k_base; [`metrics`] retains auxiliary bytes/4 estimates.
//! The optional Python worker compares Headroom components, not a second headline counter.

pub mod component_cases;
pub mod domains;
pub mod metrics;
pub mod shared_set;

use serde_json::{Map, Value, json};
use std::sync::OnceLock;
use tokenless_ccr::StashStore;
use tokenless_compressors::{
    JsonCompressionConfig, JsonCompressionContext, JsonCompressor, JsonOutcome, RecoveryMethod,
};

/// Standard JSON domain input shared by measurement and performance tests.
pub fn content_json_input(count: usize) -> String {
    let rows = (0..count)
        .map(|index| serde_json::json!({"id": index, "label": format!("required_value_{index}")}))
        .collect::<Vec<_>>();
    // String keys and finite integer Value payloads guarantee serializability.
    serde_json::to_string_pretty(&rows).expect("controlled JSON values serialize")
}

/// Standard search records with bound paths and line numbers.
pub fn content_search_input(count: usize) -> String {
    (0..count)
        .map(|index| {
            format!("fixtures/repeated_directory/source.rs:{index}:required_value_{index}\n")
        })
        .collect()
}

/// Standard path list with one shared directory prefix.
pub fn content_paths_input(count: usize) -> String {
    (0..count)
        .map(|index| format!("fixtures/repeated_directory/source_{index}.rs\n"))
        .collect()
}

/// Standard table; delimiters alter representation, never fixture facts.
pub fn content_tabular_input(count: usize, separator: &str) -> String {
    format!(
        "\"id\"{separator}\"label\"{separator}\"score\"\r\n{}",
        (0..count)
            .map(|index| format!(
                "\"{index}\"{separator}\"required_value_{index}\"{separator}\"{index}.00\"\r\n"
            ))
            .collect::<String>()
    )
}

/// Standard build log with an error diagnostic after routine progress.
pub fn content_build_log_input(count: usize) -> String {
    format!(
        "{}error[E0308]: required_diagnostic\n --> src/required_source.rs:12:4\nexpected bool, found String\n",
        (0..count)
            .map(|index| format!("   Compiling fixture_dependency_{index} v1.0.0\n"))
            .collect::<String>()
    )
}

/// Standard HTML with controlled CSS redundancy and stable required body facts.
pub fn content_html_input(count: usize) -> String {
    format!(
        "<!doctype html><html><head><style>{}</style></head><body><main><h1>required_heading</h1><p>Complete explanatory evidence must survive rendering, including required_value_middle.</p><pre><code>required_code = 42</code></pre></main></body></html>",
        "a { color:red; padding:1px; }".repeat(count)
    )
}

/// Runs the default JSON compressor and parses its JSON representation.
pub fn compress_json(value: &Value) -> Value {
    compress_json_with(value, JsonCompressionConfig::default(), None).0
}

/// Runs the JSON compressor with explicit limits and an optional Stash store.
///
/// [`RecoveryMethod::Shell`] matches the default CLI recovery entry point so
/// Stash-backed tests exercise its instruction format and truncation budget.
/// Without a Stash (including the current latency benches), the recovery method
/// does not affect output or compression metrics.
pub fn compress_json_with(
    value: &Value,
    config: JsonCompressionConfig,
    stash: Option<&dyn StashStore>,
) -> (Value, JsonOutcome) {
    let input = serde_json::to_string(value).expect("JSON value serializes");
    let outcome = JsonCompressor::new(config)
        .compress(
            &input,
            &JsonCompressionContext {
                recovery: &RecoveryMethod::Shell,
                stash,
                allow_toon: false,
                min_toon_chars: usize::MAX,
                allow_unrecoverable: true,
                embedded_html: false,
                embedded_content: false,
                is_error: false,
            },
        )
        .expect("serialized JSON value parses");
    let output = serde_json::from_str(&outcome.output).expect("JSON compressor emitted JSON");
    (output, outcome)
}

// Canonical fixtures from python/gen_fixtures.py back both latency and correctness.
// The optional Python comparison worker receives the same exported input bytes.
// without adding a build-time codegen step. The strings are compile-time
// constants we control, so `expect` on parse cannot fire for a committed
// fixture; a failure here means the fixture file was hand-edited into invalid
// JSON, which should surface loudly.
const RECORDS_JSON: &str = include_str!("../fixtures/records.json");
const RECORD_REDUCTION_JSON: &str = include_str!("../fixtures/record_reduction.json");
const TOOL_RESPONSE_JSON: &str = include_str!("../fixtures/tool_response.json");
const SCHEMA_SEARCH_JSON: &str = include_str!("../fixtures/schema_search.json");

/// Parsed, cached canonical records. Backs `response_items` so the latency
/// curve runs on the same committed records used by component measurements.
fn records() -> &'static [Value] {
    static CACHE: OnceLock<Vec<Value>> = OnceLock::new();
    CACHE.get_or_init(|| match serde_json::from_str::<Value>(RECORDS_JSON) {
        Ok(Value::Array(items)) => items,
        _ => panic!("fixtures/records.json must be a JSON array of records"),
    })
}

/// A minimal OpenAI function-calling schema with `n` string parameters.
///
/// Used by schema latency/retention benches. Each parameter carries a short
/// description so the compressor has real work to do.
pub fn schema_with_params(n: usize) -> Value {
    let mut props = Map::new();
    for i in 0..n {
        props.insert(
            format!("param_{i}"),
            json!({
                "type": "string",
                "description": format!("Parameter number {i}. A short human-readable hint.")
            }),
        );
    }
    json!({
        "function": {
            "name": "example_tool",
            "description": "An example tool used to exercise schema compression.",
            "parameters": { "type": "object", "properties": props }
        }
    })
}

/// A schema whose function/param descriptions are long enough to force
/// truncation (well past the 256/160 defaults).
pub fn schema_long_description() -> Value {
    let long = "This is a deliberately verbose description. ".repeat(40);
    json!({
        "function": {
            "name": "verbose_tool",
            "description": long.clone(),
            "parameters": {
                "type": "object",
                "properties": {
                    "field": { "type": "string", "description": long }
                }
            }
        }
    })
}

/// A deeply-structured schema with exponential branching: `fields` top-level
/// properties, each nested `depth` levels via both `anyOf` and
/// `properties.child` at every level — producing 2^depth leaves per field
/// (exponential fan-out, not a linear chain).
pub fn schema_complex(fields: usize, depth: usize) -> Value {
    // Leaf/branch descriptions (~105–106 chars) are within the default
    // 160-char limit; truncation triggers only with lower thresholds.
    fn nest(depth: usize) -> Value {
        if depth == 0 {
            return json!({
                "type": "string",
                "title": "Leaf",
                "examples": ["a", "b"],
                "description": "Leaf description providing context about this terminal node in the schema tree, padded to a realistic length for benchmarking."
            });
        }
        json!({
            "type": "object",
            "title": "Branch",
            "description": "Branch description providing context about this intermediate node, padded with extra words to reach a realistic parameter length.",
            "anyOf": [ nest(depth - 1) ],
            "properties": { "child": nest(depth - 1) }
        })
    }
    let mut props = Map::new();
    for i in 0..fields {
        props.insert(format!("f_{i}"), nest(depth));
    }
    json!({
        "function": {
            "name": "complex_tool",
            "description": "Complex tool description.",
            "parameters": { "type": "object", "properties": props }
        }
    })
}

/// A batch (JSON array) of `n` uniform simple schemas (3 params each).
pub fn schema_batch(n: usize) -> Value {
    Value::Array((0..n).map(|_| schema_with_params(3)).collect())
}

/// A batch of `n` schemas with diverse complexity.
///
/// The distribution within every 10 items is: 4 simple (3 params), 3 medium
/// (8 params), 2 long-description, 1 complex (5 fields, depth 2). Remaining
/// items cycle through the same pattern.
pub fn schema_batch_diverse(n: usize) -> Value {
    let items: Vec<Value> = (0..n)
        .map(|i| match i % 10 {
            0..4 => schema_with_params(3),
            4..7 => schema_with_params(8),
            7 | 8 => schema_long_description(),
            _ => schema_complex(5, 2),
        })
        .collect();
    Value::Array(items)
}

/// A small API response (~1KB) — a single object with enough fields to fill
/// approximately one kilobyte of serialized JSON.
pub fn response_small() -> Value {
    json!({
        "status": "ok",
        "id": "req_12345",
        "message": "Operation completed successfully. The server processed the request without errors and returned the expected result payload to the caller.",
        "timestamp": "2024-01-15T10:30:00.000Z",
        "request_id": "a1b2c3d4-e5f6-7890-abcd-ef1234567890",
        "data": {
            "value": 42,
            "label": "answer",
            "category": "computation",
            "metadata": {
                "source": "internal_calculator",
                "confidence": 0.99,
                "model_version": "v2.3.1",
                "processing_time_ms": 12,
                "pipeline": "default_fast_path",
                "attempt": 1
            },
            "tags": ["math", "deterministic", "cached", "fast-path", "verified"],
            "related_ids": ["ref_001", "ref_002", "ref_003", "ref_004", "ref_005"]
        },
        "pagination": {
            "page": 1,
            "per_page": 25,
            "total": 1,
            "has_more": false
        },
        "debug": {
            "region": "us-east-1",
            "node": "worker-07",
            "cache_hit": true,
            "trace_id": "trace-9f8e7d6c5b4a3210",
            "latency_ms": 3,
            "route": "/api/v2/compute"
        },
        "headers": {
            "x-request-id": "a1b2c3d4-e5f6-7890-abcd-ef1234567890",
            "x-ratelimit-remaining": "4999",
            "content-type": "application/json; charset=utf-8",
            "x-powered-by": "tokenless-engine/0.7.4"
        },
        "links": {
            "self": "https://api.example.com/v2/compute/req_12345",
            "next": null,
            "docs": "https://docs.example.com/api/compute"
        }
    })
}

/// Generates a JSON array with `n` response items from the canonical records.
/// If `n` exceeds the fixture's record count (1000), silently truncates to 1000.
pub fn response_items(n: usize) -> Value {
    Value::Array(records().iter().take(n).cloned().collect())
}

/// Focused record collection with a critical anomaly at index 31.
pub fn response_record_reduction() -> Value {
    serde_json::from_str(RECORD_REDUCTION_JSON)
        .expect("fixtures/record_reduction.json is valid JSON")
}

/// A ~1MB response — the canonical records cycled to fill approximately one
/// megabyte of serialized JSON. The 1000-record fixture (~326KB) is repeated
/// ~3.2× to reach the target size.
pub fn response_huge() -> Value {
    let recs = records();
    // Each record is ~326 bytes serialized; 3200 records ≈ 1,043,200 bytes ≈ 1MB.
    let items: Vec<Value> = recs.iter().cycle().take(3200).cloned().collect();
    Value::Array(items)
}

/// The canonical tool response (`fixtures/tool_response.json`): a synthetic
/// envelope wrapping 60 records plus diagnostic fields. Its compact form is a
/// preservation control: JSON compression retains every value without savings.
/// The rate suite separately exercises compaction of its pretty-printed form;
/// focused fixtures cover record reduction and bounds. This is not a typical
/// tool-response compression rate.
///
/// Measured for BOTH latency (here) and compression rate (Rust in-process),
/// so the two numbers describe the same bytes.
pub fn response_canonical() -> Value {
    serde_json::from_str(TOOL_RESPONSE_JSON).expect("fixtures/tool_response.json is valid JSON")
}

/// The canonical function-calling schema (`fixtures/schema_search.json`),
/// measured for BOTH schema-compression latency and compression rate.
pub fn schema_canonical() -> Value {
    serde_json::from_str(SCHEMA_SEARCH_JSON).expect("fixtures/schema_search.json is valid JSON")
}

/// A response with one very long string field (`chars` characters).
pub fn response_long_string(chars: usize) -> Value {
    json!({ "log": "x".repeat(chars) })
}

/// An object nested `depth` levels deep under repeated `child` keys.
pub fn response_deep_nesting(depth: usize) -> Value {
    let mut v = json!({ "leaf": "value" });
    for _ in 0..depth {
        v = json!({ "child": v });
    }
    v
}

/// A response with a highly repetitive array — the same record repeated `n`
/// times — to probe how repetition interacts with truncation.
pub fn response_high_repetition(n: usize) -> Value {
    let one = json!({ "kind": "event", "code": 200, "note": "repeated payload" });
    Value::Array(vec![one; n])
}

/// Representative shell commands for RTK rewrite measurement.
///
/// Deterministic, hard-coded samples covering build, package management,
/// testing, pipelines, and version control — the verbose command shapes the
/// RTK rewriter targets. Each entry is `(label, command)`: labels name the
/// criterion measurement points and the report rows, commands are what gets
/// passed to `rtk rewrite`.
pub fn rtk_command_samples() -> &'static [(&'static str, &'static str)] {
    &[
        (
            "cargo_build",
            "cargo build --release --manifest-path ./Cargo.toml 2>&1",
        ),
        (
            "npm_install",
            "npm install --save-dev --legacy-peer-deps 2>&1",
        ),
        ("pytest", "python -m pytest tests/ -v --tb=short 2>&1"),
        (
            "find_pipeline",
            "find . -name \"*.rs\" -type f | xargs wc -l | sort -rn | head -20",
        ),
        ("git_log", "git log --oneline --graph --all --decorate -30"),
        (
            "grep_pipeline",
            "cat /var/log/app.log | grep -i error | sort | uniq -c | sort -rn | head -10",
        ),
        (
            "docker_ps",
            "docker ps --all --format \"table {{.Names}}\\t{{.Status}}\\t{{.Image}}\"",
        ),
    ]
}

/// A flat object suitable for TOON encoding benches.
pub fn toon_flat() -> Value {
    json!({
        "name": "fixture_entity_001",
        "born": 1815,
        "fields": ["mathematics", "computing"],
        "active": true
    })
}

/// A 3-level nested structure with a small tabular array — TOON's sweet spot.
pub fn toon_nested() -> Value {
    json!({
        "team": {
            "name": "core",
            "members": [
                { "id": 1, "role": "lead",  "years": 5 },
                { "id": 2, "role": "dev",   "years": 3 },
                { "id": 3, "role": "dev",   "years": 2 }
            ],
            "meta": { "region": "eu", "tier": { "level": 2, "name": "gold" } }
        }
    })
}

/// A larger uniform table of `rows` rows — TOON encodes these very compactly.
pub fn toon_table(rows: usize) -> Value {
    let items: Vec<Value> = (0..rows)
        .map(|i| json!({ "id": i, "name": format!("row-{i}"), "value": i * 7 }))
        .collect();
    json!({ "rows": items })
}
