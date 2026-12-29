# Benchmark Result Reporting

[中文版](README_zh.md)

Generate two result reports from any non-empty subset of L1–L4 measurements.
This is an offline reader: it never launches compressors, Docker, model calls or
reference processes. Missing layers and unknown metrics remain unmeasured, not
zero or perfect. Results keep their original measurement identity; this tool
does not certify that old results describe a newer source revision.

## Requirements and entrypoint

Python 3.12 or later, standard library only. Run from this directory:

```bash
python3 -m reportgen --l1 <component-result.json> --out <report-directory>
python3 -m reportgen --l2 <measurements.json> --out <report-directory>
python3 -m reportgen --l3 <scenario-report.json> --out <report-directory>
python3 -m reportgen --l4 <collected-run-directory> --out <report-directory>
```

Combine flags for any subset and repeat a flag for additional rounds or inputs:

```bash
python3 -m reportgen --l1 <component-result.json> --l2 <measurements.json> --out <report-directory>
python3 -m reportgen --l2 <round-one.json> --l2 <round-two.json> --out <report-directory>
python3 -m reportgen --l3 <scenario-report.json> --llm l3=<model-results-directory> --out <report-directory>
```

Outputs are `tokenless-report_zh.md` (Tokenless and its necessary baseline) and
`comparison-report_zh.md` (both products when measured). Each includes measured
rows, strengths/limitations supported by those rows, plain-language definitions
and unavailable metrics. Reports are generated artifacts, not committed data.
Do not place the output directory inside an input run tree. Both fixed output
filenames are checked against source JSON and model-evidence files, including
symlink and hard-link aliases, before any write.

## Accepted input contracts

JSON inputs accept a single leading UTF-8 byte order mark (BOM), including
the model evaluation plan and statistics passed to `--llm`. The reader leaves
the source files untouched and writes both reports as UTF-8 without a BOM.

| Layer | Input | Boundaries |
|---|---|---|
| L1 | Current `compression_rate --json` canonical aggregates; optional row-based `component_cases`, `component_domains` or Headroom component-worker JSON | Legacy byte estimates are displayed only in a separate source-aggregate table, never reconstructed as measured rows, independent N or provider billing. Row-based candidates are not production acceptance. Duplicate measurements keep known retention counts once. Conflicting counts stop generation before either report is written. |
| L2 | Current `report.json` category aggregates, or row-based `measurements.json` schema 1/2 (`text_store` references in schema 2) | The aggregate table shows how many retention checks passed out of the total recorded for each category. Aggregate-only input is not reconstructed into samples. Row inputs combine repeated timings per exact processing condition; distinct RTK commands stay separate. Duplicate measurements keep known retention counts once. Conflicting counts stop generation before either report is written. |
| L3 | `report.json` with scenarios and optional sibling `lifecycle.json` | Source-document fingerprints keep different runs separate. Native scenarios and capability overlays have separate savings and paired comparisons. Rows with neither origin flag form a separate group labelled 场景来源未记录 (origin unrecorded). When present, `headroom_native` and `capability_overlay` must be booleans. If both are present they must be opposite, or report generation stops with a row error. Lifecycle supplies actual input/output identity and mode. Only confirmed non-empty string entry arrays count as applicable; gap rows retain token counts but no efficacy, fact or model scores. Without lifecycle, model scores cannot be bound. Shared reference timing is labelled. Conflicting retention counts for duplicate scenarios within one document stop generation. |
| L4 | Root containing `out/repeat-N/arm-X`, optional `eval/`; or collected host directories with that layout | Selection, prediction digest and matching scoring evidence determine solved counts. Each resolved ID must occur in the selected tasks and in the predictions matching that digest. Object-form predictions use a non-empty nested `instance_id` when present, otherwise the dictionary key; list-form entries require a unique, nonblank `instance_id`; colliding or blank identities are refused. Missing recorded run identity is explicit: evidence fingerprints identify an input window, not a stable production run; cumulative metadata and duplicate observations remain visible. Invalid recorded IDs are refused. Missing scoring stays unscored; a partial evaluation whose submitted task is listed in `error_ids` also stays unscored, and completed zero-prediction tasks stay in the denominator. |

Repeated L1 or L2 observations of one measurement count as one sample and
retain all timings. The reports compare recognized recovery labels,
dispositions and operations separately. Label order and repetition do not
matter. `compressed` and `applied` mean that the candidate was used. A `dry_run`
measures the candidate and returns the original. Mixing it with `applied`
for the same measurement stops the command with status 2 before either
report is written, as does any conflict between recognized sets in one field.

Known labels take precedence over a missing or wholly unrecognized value.
A recovery or disposition that mixes known and unknown labels keeps a generic
unknown marker after merging. Even for a single observation, L1 and L2 use
exact operation names separated by ` + `. A name embedded in longer text
such as `rtk json_cleanup` does not count. L1 component tags inside brackets
still use the component's tag mapping.

Check L1 `retention_form`, `disposition` and `mechanism` or L2 `recoverability`,
`disposition` and `applied_operations` before retrying.

For L2 rows with `input_ref` or `output_ref`, omit the corresponding inline
field or set it to `null` to use only the referenced text. Any other inline
value must be a string identical to the stored text. An empty string matches
only empty stored text. On a mismatch the Python reader exits with status 2
before writing either report and identifies the zero-based row and field.
The separate Rust L1 shared-evidence reader uses the referenced input without
comparing a redundant inline value.

The reporting PR works independently against the current aggregate producers;
row-based formats are optional and require the version of the producer that
emits them. No unpublished branch or external converter is required for
aggregate input. Missing row-level information stays unmeasured. L3 rates above
100% are refused; negative savings represent legitimate output expansion.

Statistical summaries count identical input bytes once per product, mode and
processing condition even when multiple sample aliases refer to them. Aliases
remain visible for provenance; different outputs are excluded from stable
summaries. For L3, `headroom_pure_ms` records PureStage latency and
`headroom_ms` records Router latency. When only Router measurements exist,
PureStage facts and latency remain unmeasured. Timing descriptions retain
their actual measurement bases.

Optional model-result directories contain `plan.json` and `stats.json` generated
by the evaluator. Only matching layer, row, product, mode and both original-input
and processed-output hashes are attached. A score for the same name but different input is not reused.
Declared input/output hashes must match any available actual text. A model result
for L3 must carry the same `source_run` in both plan and stats: SHA-256 of the
UTF-8 `json.dumps(report_document, sort_keys=True, ensure_ascii=False)` text.
Missing provenance remains unmeasured, including single-source imports;
conflicting plan/stats provenance is rejected. Source-run identity is part of
the lookup: importing scores for one run leaves other valid runs unmeasured,
and multiple score directories bind each run independently. Incomplete answers
do not become full scores. Reading these files is not a new model run and needs
no provider credentials. Provenance is validated once per score directory even
when its stats rows are empty. Explicitly supplied evidence that cannot bind
produces a path-free stderr diagnostic and a report-level directory notice,
rather than silently looking like an omitted model result. The notice does not
label scored, unrelated Headroom or inapplicable rows as unscored; row limits
retain only their specific binding reason. Empty and unrelated directories are
still visible even when no measurement row can be associated with them.

When both `started_at` and `ended_at` are present in L4 run metadata, the
report checks both UTC offsets before calculating elapsed time. An offset
with minutes or seconds above 59 (such as `+00:60`) stops generation with
exit code 2. A missing endpoint or an end time before the start leaves the
duration unmeasured. Equal instants give zero seconds. The order of the
timestamps does not affect the task score.

L4 input/output/cache-read/request fields must be non-negative integers; null,
strings, booleans and known aggregate mismatches are not valid billing observations.
L4 ignores one leading UTF-8 BOM in each selection, metadata, predictions,
instance usage and tool-result file when identifying an input window.
Every other byte counts. Copies that differ only by a BOM or location
count as repeated observations of one window, with task usage counted once.
The `.eval-complete` marker still binds a score to the exact prediction
bytes. Adding or removing a BOM in `preds.json` after evaluation invalidates
that binding. Rerun evaluation on the changed file to obtain a matching score.
The reader checks the score and identifies the window from one read of
`preds.json`. Import the file again to see any later changes.
Different windows remain distinct. For identical windows, validated scoring supersedes missing
scoring in any import order. The CLI exits with status 2 if two validated
evaluations disagree on the number of resolved tasks or on which tasks were
resolved, even when the counts agree. It compares the task sets using an
internal fingerprint and omits task names from the error. If this happens,
check both evaluations against the original results and rerun with the verified snapshot.
The non-additive multi-window marker requires a producer-recorded run ID;
without one, cross-collection association is unavailable and separate windows
must not be assumed additive. Evidence-free arm directories are rejected;
missing predictions without completion evidence leave submitted patches unknown.
Evidence-free errors identify the input and collected-root ordinals, repeat and
arm without exposing the original directory path.
For L4 runs, `attempt_complete` applies only to `selection.json`. Without that
file, completion requires an `ended_at` in `run_metadata.json` in the
[collector's extended timestamp format](../l4-end-to-end/README.md),
such as `2026-12-01T00:00:00Z`. A compact time such as `20261201T004500Z` can
still be used to calculate duration, but cannot establish completion on its own.

Official repair tests retain their FAIL_TO_PASS/PASS_TO_PASS meaning. A passed
patch does not prove compression was active, and the reader does not invent L4
semantic retention, compression savings, cloud prices or total billing.

## Privacy and verification

The reader never includes original text, raw model answers, host directories,
auth headers or arbitrary metadata. Samples, datasets and displayed fingerprints
use HMAC pseudonyms with a per-invocation random key; raw dataset names do not
appear in summaries. For stable labels across invocations, explicitly supply
`REPORTGEN_SALT` as a private environment value and retain it securely; it is
never logged or written to the reports. Pseudonyms are not a complete anonymity
guarantee. Mode/content/tokenizer descriptions use a controlled vocabulary.
Before any output is
written, the whole generated text is checked for addresses, private directories,
email and credential material. `--forbid <identifier>` adds operator-specific
names or identifiers to the output denylist; these values are not logged.
Pattern checks cannot recognize every possible person's name: the conservative
field selection and anonymized labels are required, not replaced by regexes.
Raw input files stay private and retain their original bytes for reproducibility.
`--verbose` sends tracebacks to private stderr for debugging; they may contain
input paths and must not be shared publicly. Normal validation errors identify
the layer and offending row/field without exposing source content. Unknown
restriction notes are visibly marked as an unregistered note, not silently lost.
L4 usage sums only selected instances and displays excluded-instance counts,
scoring status and its limitations.

```bash
python3 -m pytest -q tests
```

The offline suite covers all 15 non-empty layer combinations, current scoring
bindings, incomplete usage, repeated inputs, privacy refusal before output and
model-score input identity. No model or Docker services are required. The
component target `make test-benchmark-reporting REPORT_TEST_PYTHON=<venv-python>`
runs the same suite from the Tokenless directory. It requires pytest only for
testing, not for report generation. At the aggregate `make test` entrypoint,
L4 and reporting have separate interpreter selectors; setting only
`L4_TEST_PYTHON` does not select the reporting interpreter. From the Tokenless
directory, supply both for Python >= 3.12:

```bash
make test L4_TEST_PYTHON=<venv-python> REPORT_TEST_PYTHON=<venv-python>
```
